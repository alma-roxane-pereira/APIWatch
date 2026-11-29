"""Tests for alerting.

The properties that matter here are not "a POST happens". They are:

- an alert is never lost, even if the process dies between the incident and
  the delivery;
- an alert never fires twice for the same transition, because a repeating
  alert gets muted and a muted alert reads as coverage;
- a broken webhook cannot slow or stop monitoring;
- a failure leaves a record of what nobody was told.

Each of those is tested directly rather than inferred from the happy path.
"""

from datetime import timedelta

import httpx
import pytest

from app import alerting
from app.config import settings
from app.models import (
    AlertEvent,
    DeliveryStatus,
    Endpoint,
    HealthStatus,
    Incident,
    MonitoringResult,
    Notification,
)

from .conftest import REFERENCE_NOW as NOW


@pytest.fixture(autouse=True)
def alerting_on(monkeypatch):
    """Enable alerting for this module only.

    The rest of the suite runs with it off, which is the default, so no other
    test starts queueing notifications as a side effect.
    """
    monkeypatch.setattr(settings, "alerts_enabled", True)
    monkeypatch.setattr(settings, "alert_webhook_url", "https://hooks.example.com/x")
    monkeypatch.setattr(settings, "alert_max_attempts", 5)


@pytest.fixture
def endpoint(db_session):
    item = Endpoint(name="Payments", url="https://api.example.com/pay?key=secret")
    db_session.add(item)
    db_session.commit()
    return item


@pytest.fixture
def incident(db_session, endpoint):
    item = Incident(
        endpoint_id=endpoint.id,
        title="Payments is returning a server error",
        error_type="http_server_error",
        started_at=NOW - timedelta(minutes=10),
        last_failure_at=NOW,
        failure_count=4,
    )
    db_session.add(item)
    db_session.commit()
    return item


def responder(status: int, body: str = "ok"):
    """A mock transport returning a fixed status."""
    return httpx.MockTransport(lambda request: httpx.Response(status, text=body))


class TestPayload:
    def test_carries_a_text_field_for_chat_clients(self, incident, endpoint):
        payload = alerting.build_payload(incident, endpoint, AlertEvent.OPENED)
        assert payload["text"].startswith("Down: Payments")

    def test_carries_structured_fields_for_real_receivers(self, incident, endpoint):
        payload = alerting.build_payload(incident, endpoint, AlertEvent.OPENED)

        assert payload["event"] == AlertEvent.OPENED
        assert payload["incident"]["id"] == incident.id
        assert payload["incident"]["failure_count"] == 4
        assert payload["incident"]["error_type"] == "http_server_error"
        assert payload["endpoint"]["name"] == "Payments"

    def test_the_url_is_sanitised(self, incident, endpoint):
        """An alert lands in a chat channel, usually readable by more people
        than the dashboard. A query string can carry an API key."""
        payload = alerting.build_payload(incident, endpoint, AlertEvent.OPENED)

        assert "secret" not in str(payload)
        assert "redacted" in payload["endpoint"]["url"]

    def test_a_recovery_message_states_the_duration(self, db_session, incident, endpoint):
        incident.resolved_at = incident.started_at + timedelta(minutes=12)
        db_session.commit()

        text = alerting.summary_line(incident, endpoint, AlertEvent.RESOLVED)
        assert "Recovered" in text
        assert "12 minutes" in text

    def test_a_short_outage_is_described_in_seconds(self, db_session, incident, endpoint):
        """Rounding a 45 second outage to "1 minutes" reads as carelessness."""
        incident.resolved_at = incident.started_at + timedelta(seconds=45)
        db_session.commit()

        assert "45 seconds" in alerting.summary_line(
            incident, endpoint, AlertEvent.RESOLVED
        )


class TestEnqueue:
    def test_queues_a_pending_notification(self, db_session, incident, endpoint):
        alerting.enqueue(db_session, incident, endpoint, AlertEvent.OPENED)
        db_session.commit()

        row = db_session.query(Notification).one()
        assert row.status == DeliveryStatus.PENDING
        assert row.event == AlertEvent.OPENED
        assert row.attempts == 0

    def test_does_not_commit(self, db_session, incident, endpoint):
        """The caller owns the transaction, so the incident and the obligation
        to announce it are written together or not at all."""
        alerting.enqueue(db_session, incident, endpoint, AlertEvent.OPENED)
        db_session.rollback()

        assert db_session.query(Notification).count() == 0

    def test_queues_nothing_when_disabled(
        self, db_session, incident, endpoint, monkeypatch
    ):
        monkeypatch.setattr(settings, "alerts_enabled", False)

        assert alerting.enqueue(db_session, incident, endpoint, AlertEvent.OPENED) is None
        assert db_session.query(Notification).count() == 0

    def test_an_unknown_event_is_a_programming_error(self, db_session, incident, endpoint):
        with pytest.raises(ValueError, match="Unknown alert event"):
            alerting.enqueue(db_session, incident, endpoint, "incident_sneezed")

    def test_the_payload_is_frozen_at_enqueue_time(
        self, db_session, incident, endpoint
    ):
        """An alert must describe the incident as it was when it fired.

        Otherwise an "opened" alert that sat in the queue while the incident
        recovered would deliver a message claiming the service is still down.
        """
        alerting.enqueue(db_session, incident, endpoint, AlertEvent.OPENED)
        db_session.commit()

        incident.failure_count = 99
        incident.title = "Changed afterwards"
        db_session.commit()

        row = db_session.query(Notification).one()
        assert row.payload["incident"]["failure_count"] == 4
        assert row.payload["incident"]["title"] != "Changed afterwards"


class TestFiresOnTransitionsOnly:
    """The property that keeps alerts from being muted."""

    def _fail(self, db, endpoint, n, *, start=NOW):
        from app import incidents as incident_service

        for i in range(n):
            db.add(
                MonitoringResult(
                    endpoint_id=endpoint.id,
                    status_code=500,
                    response_time_ms=10.0,
                    result=HealthStatus.FAILED,
                    error_type="http_server_error",
                    checked_at=start + timedelta(seconds=i),
                )
            )
            db.flush()
            incident_service.update_for_check(
                db, endpoint, HealthStatus.FAILED, checked_at=start + timedelta(seconds=i)
            )
        db.commit()

    def test_one_alert_per_incident_however_long_it_lasts(self, db_session, endpoint):
        """Ten consecutive failures are one outage, not eight alerts."""
        self._fail(db_session, endpoint, 10)

        opened = (
            db_session.query(Notification)
            .filter(Notification.event == AlertEvent.OPENED)
            .all()
        )
        assert len(opened) == 1

    def test_no_alert_before_the_threshold(self, db_session, endpoint):
        self._fail(db_session, endpoint, 2)
        assert db_session.query(Notification).count() == 0

    def test_resolution_sends_exactly_one_recovery_alert(self, db_session, endpoint):
        from app import incidents as incident_service

        self._fail(db_session, endpoint, 4)

        later = NOW + timedelta(minutes=1)
        db_session.add(
            MonitoringResult(
                endpoint_id=endpoint.id,
                status_code=200,
                response_time_ms=10.0,
                result=HealthStatus.OPERATIONAL,
                checked_at=later,
            )
        )
        db_session.flush()
        incident_service.update_for_check(
            db_session, endpoint, HealthStatus.OPERATIONAL, checked_at=later
        )
        db_session.commit()

        events = [n.event for n in db_session.query(Notification).all()]
        assert events.count(AlertEvent.OPENED) == 1
        assert events.count(AlertEvent.RESOLVED) == 1

    def test_a_success_with_no_open_incident_alerts_nobody(self, db_session, endpoint):
        from app import incidents as incident_service

        incident_service.update_for_check(
            db_session, endpoint, HealthStatus.OPERATIONAL, checked_at=NOW
        )
        db_session.commit()

        assert db_session.query(Notification).count() == 0


@pytest.mark.anyio
class TestDelivery:
    async def test_a_successful_post_marks_it_sent(self, db_session, incident, endpoint):
        alerting.enqueue(db_session, incident, endpoint, AlertEvent.OPENED)
        db_session.commit()

        async with httpx.AsyncClient(transport=responder(200)) as client:
            delivered, failed = await alerting.deliver_pending(db_session, client)

        assert (delivered, failed) == (1, 0)
        row = db_session.query(Notification).one()
        assert row.status == DeliveryStatus.SENT
        assert row.delivered_at is not None
        assert row.last_error is None

    async def test_the_webhook_receives_the_frozen_payload(
        self, db_session, incident, endpoint
    ):
        seen = {}

        def handler(request):
            import json

            seen.update(json.loads(request.content))
            return httpx.Response(200)

        alerting.enqueue(db_session, incident, endpoint, AlertEvent.OPENED)
        db_session.commit()

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await alerting.deliver_pending(db_session, client)

        assert seen["event"] == AlertEvent.OPENED
        assert seen["source"] == "apiwatch"
        assert seen["incident"]["failure_count"] == 4

    async def test_a_500_is_retried_with_backoff(self, db_session, incident, endpoint):
        alerting.enqueue(db_session, incident, endpoint, AlertEvent.OPENED)
        db_session.commit()

        async with httpx.AsyncClient(transport=responder(500, "boom")) as client:
            delivered, failed = await alerting.deliver_pending(db_session, client)

        assert (delivered, failed) == (0, 1)
        row = db_session.query(Notification).one()
        assert row.status == DeliveryStatus.PENDING
        assert row.attempts == 1
        assert "500" in row.last_error
        assert row.next_attempt_at > row.created_at

    async def test_a_404_is_not_retried(self, db_session, incident, endpoint):
        """A rejected request will not be accepted on the fifth try.

        Spending four retries confirming a misconfigured URL delays nothing
        useful and hides the real problem behind "pending".
        """
        alerting.enqueue(db_session, incident, endpoint, AlertEvent.OPENED)
        db_session.commit()

        async with httpx.AsyncClient(transport=responder(404, "no such hook")) as client:
            await alerting.deliver_pending(db_session, client)

        row = db_session.query(Notification).one()
        assert row.status == DeliveryStatus.FAILED
        assert row.attempts == 1

    async def test_a_429_is_retried(self, db_session, incident, endpoint):
        """Rate limiting is temporary, unlike the rest of the 4xx range."""
        alerting.enqueue(db_session, incident, endpoint, AlertEvent.OPENED)
        db_session.commit()

        async with httpx.AsyncClient(transport=responder(429)) as client:
            await alerting.deliver_pending(db_session, client)

        assert db_session.query(Notification).one().status == DeliveryStatus.PENDING

    async def test_a_timeout_is_recorded_not_raised(self, db_session, incident, endpoint):
        def handler(request):
            raise httpx.ReadTimeout("too slow", request=request)

        alerting.enqueue(db_session, incident, endpoint, AlertEvent.OPENED)
        db_session.commit()

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            delivered, failed = await alerting.deliver_pending(db_session, client)

        assert (delivered, failed) == (0, 1)
        assert "timed out" in db_session.query(Notification).one().last_error

    async def test_an_unreachable_host_is_recorded_not_raised(
        self, db_session, incident, endpoint
    ):
        def handler(request):
            raise httpx.ConnectError("refused", request=request)

        alerting.enqueue(db_session, incident, endpoint, AlertEvent.OPENED)
        db_session.commit()

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await alerting.deliver_pending(db_session, client)

        row = db_session.query(Notification).one()
        assert row.status == DeliveryStatus.PENDING
        assert "ConnectError" in row.last_error

    async def test_an_unexpected_error_cannot_escape(
        self, db_session, incident, endpoint
    ):
        """The property this module exists for: alerting cannot break monitoring.

        A delivery raising into the scheduler would have APScheduler drop the
        job, and alerting would stop silently for the life of the process.
        """

        def handler(request):
            raise RuntimeError("something nobody predicted")

        alerting.enqueue(db_session, incident, endpoint, AlertEvent.OPENED)
        db_session.commit()

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            delivered, failed = await alerting.deliver_pending(db_session, client)

        assert (delivered, failed) == (0, 1)
        assert "unexpected RuntimeError" in db_session.query(Notification).one().last_error

    async def test_attempts_are_exhausted_and_the_record_kept(
        self, db_session, incident, endpoint, monkeypatch
    ):
        """A misconfigured webhook must leave evidence of what was missed."""
        monkeypatch.setattr(settings, "alert_max_attempts", 3)

        alerting.enqueue(db_session, incident, endpoint, AlertEvent.OPENED)
        db_session.commit()
        row = db_session.query(Notification).one()

        async with httpx.AsyncClient(transport=responder(503)) as client:
            for _ in range(3):
                row.next_attempt_at = NOW - timedelta(seconds=1)
                db_session.commit()
                await alerting.deliver_pending(db_session, client, now=NOW)

        db_session.refresh(row)
        assert row.status == DeliveryStatus.FAILED
        assert row.attempts == 3
        # Kept, not deleted: this row is the answer to "what did we miss?"
        assert db_session.query(Notification).count() == 1
        assert row.payload["incident"]["id"] == incident.id

    async def test_a_sent_alert_is_never_sent_again(self, db_session, incident, endpoint):
        calls = []

        def handler(request):
            calls.append(1)
            return httpx.Response(200)

        alerting.enqueue(db_session, incident, endpoint, AlertEvent.OPENED)
        db_session.commit()

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await alerting.deliver_pending(db_session, client)
            await alerting.deliver_pending(db_session, client)
            await alerting.deliver_pending(db_session, client)

        assert len(calls) == 1

    async def test_delivery_does_nothing_when_disabled(
        self, db_session, incident, endpoint, monkeypatch
    ):
        alerting.enqueue(db_session, incident, endpoint, AlertEvent.OPENED)
        db_session.commit()
        monkeypatch.setattr(settings, "alerts_enabled", False)

        async with httpx.AsyncClient(transport=responder(200)) as client:
            assert await alerting.deliver_pending(db_session, client) == (0, 0)

        assert db_session.query(Notification).one().status == DeliveryStatus.PENDING


class TestQueueOrdering:
    def test_nothing_is_due_before_its_next_attempt_time(
        self, db_session, incident, endpoint
    ):
        alerting.enqueue(db_session, incident, endpoint, AlertEvent.OPENED)
        db_session.commit()
        row = db_session.query(Notification).one()
        row.next_attempt_at = NOW + timedelta(minutes=5)
        db_session.commit()

        assert alerting.due_notifications(db_session, now=NOW) == []

    def test_oldest_first(self, db_session, incident, endpoint):
        """An outage message arriving after its recovery message is confusing."""
        first = alerting.enqueue(db_session, incident, endpoint, AlertEvent.OPENED, now=NOW)
        second = alerting.enqueue(
            db_session, incident, endpoint, AlertEvent.RESOLVED, now=NOW + timedelta(minutes=1)
        )
        db_session.commit()

        due = alerting.due_notifications(db_session, now=NOW + timedelta(hours=1))
        assert [n.id for n in due] == [first.id, second.id]

    def test_the_pass_is_bounded(self, db_session, incident, endpoint):
        """One large backlog must not monopolise a tick."""
        for _ in range(30):
            alerting.enqueue(db_session, incident, endpoint, AlertEvent.OPENED)
        db_session.commit()

        assert len(alerting.due_notifications(db_session, limit=20)) == 20

    def test_undelivered_count_reports_the_backlog(self, db_session, incident, endpoint):
        for _ in range(3):
            alerting.enqueue(db_session, incident, endpoint, AlertEvent.OPENED)
        db_session.commit()

        assert alerting.undelivered_count(db_session) == 3

    def test_deleting_an_incident_removes_its_notifications(
        self, db_session, incident, endpoint
    ):
        """The BUG-007 property, for the newest table."""
        alerting.enqueue(db_session, incident, endpoint, AlertEvent.OPENED)
        db_session.commit()

        db_session.delete(incident)
        db_session.commit()

        assert db_session.query(Notification).count() == 0


class TestStartupConfiguration:
    def test_a_valid_url_passes(self):
        alerting.check_configuration()

    def test_enabled_without_a_url_stops_startup(self, monkeypatch):
        monkeypatch.setattr(settings, "alert_webhook_url", "")
        with pytest.raises(alerting.AlertConfigurationError, match="ALERT_WEBHOOK_URL"):
            alerting.check_configuration()

    def test_a_non_http_scheme_stops_startup(self, monkeypatch):
        monkeypatch.setattr(settings, "alert_webhook_url", "ftp://example.com/x")
        with pytest.raises(alerting.AlertConfigurationError, match="http"):
            alerting.check_configuration()

    def test_a_url_without_a_host_stops_startup(self, monkeypatch):
        monkeypatch.setattr(settings, "alert_webhook_url", "https:///nohost")
        with pytest.raises(alerting.AlertConfigurationError, match="host"):
            alerting.check_configuration()

    def test_plain_http_warns_but_is_allowed(self, monkeypatch, caplog):
        """An internal relay on a trusted network is a reasonable target.

        Allowed, but an alert body names which service broke and how, so it is
        worth saying out loud.
        """
        monkeypatch.setattr(settings, "alert_webhook_url", "http://relay.internal/x")

        with caplog.at_level("WARNING"):
            alerting.check_configuration()

        assert "unencrypted" in caplog.text

    def test_disabled_needs_no_url(self, monkeypatch):
        monkeypatch.setattr(settings, "alerts_enabled", False)
        monkeypatch.setattr(settings, "alert_webhook_url", "")
        alerting.check_configuration()

    def test_a_private_address_is_allowed(self, monkeypatch):
        """Deliberately different from the monitored-endpoint rule.

        The SSRF guard refuses private destinations for endpoints, because
        those arrive from the API as untrusted input. This URL comes from the
        environment, set by whoever runs the process, and an internal relay is
        a legitimate target. Pinned as a test so the asymmetry is a decision
        rather than something a later change quietly "fixes".
        """
        monkeypatch.setattr(settings, "alert_webhook_url", "https://10.0.0.5/hook")
        alerting.check_configuration()
