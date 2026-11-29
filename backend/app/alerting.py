"""Telling somebody when an incident opens or resolves.

Until this module existed, APIWatch recorded outages faithfully and told
nobody. That made it a dashboard you had to remember to look at, which is the
opposite of what monitoring is for.

## How it works

An incident transition writes a `Notification` row in the same transaction as
the incident itself. A scheduler job then delivers pending rows over HTTP with
bounded retries. The reasoning for the queue - rather than a POST at the point
of the event - is in the `Notification` docstring; the short version is that
the obvious implementation loses alerts during exactly the conditions that
produce them.

## Two deliberate asymmetries with the rest of the project

**The SSRF guard is not applied to the webhook URL, and that is correct.**
`url_policy.py` refuses private and link-local destinations for monitored
endpoints, because those arrive from the API and are untrusted input. The
webhook URL arrives from the environment, set by whoever runs the process. A
chat service or an internal alert relay on a private address is a completely
legitimate target, and refusing it would make this feature useless for the
deployments most likely to want it. The trust boundary is different, so the
rule is different - stated here because "we validate URLs everywhere except
this one" otherwise reads as an oversight.

What is still enforced: the URL must parse, must be http or https, and is
checked once at startup rather than on every delivery, so a typo is a startup
error instead of a silent failure discovered during an outage.

**Failures are logged loudly, not raised.** An alerting system that can break
monitoring has inverted its own purpose. Every delivery failure is contained,
recorded on the row, and retried.

## What is deliberately not here

No alert grouping, no escalation, no on-call schedules, no suppression
windows, no digest mode. Each is a real feature of a real alerting system and
each is a project of its own. What exists is the thing whose absence made the
rest of the tool incomplete: a message, to somewhere, when the state changes.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from urllib.parse import urlparse

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import settings
from .models import (
    AlertEvent,
    DeliveryStatus,
    Endpoint,
    Incident,
    Notification,
    utcnow,
)
from .monitoring import sanitize_url

logger = logging.getLogger(__name__)


# Backoff between delivery attempts, in seconds, indexed by attempt number.
#
# Starts fast because a receiver that is briefly unreachable is the common
# case and a two-second retry often succeeds. Grows to minutes because beyond
# that the receiver is down rather than busy, and hammering it helps nobody.
# The last value repeats for any further attempts.
BACKOFF_SECONDS = (2, 10, 60, 300)

# How much of a receiver's error response to keep. Enough to identify the
# problem, not enough for an HTML error page to fill the table.
MAX_ERROR_CHARS = 400


class AlertConfigurationError(RuntimeError):
    """Raised at startup when alerting is enabled but unusable."""


def check_configuration() -> None:
    """Validate the webhook URL at startup, not at delivery time.

    A typo in a webhook URL that is only discovered when an incident opens is
    discovered during an outage, by someone who is already busy, and announces
    itself as silence rather than as an error. Checking at startup converts
    that into a message on a calm day.
    """
    if not settings.alerts_enabled:
        logger.info(
            "Alerting is disabled. Incidents will be recorded but nobody will "
            "be notified. Set ALERT_WEBHOOK_URL to enable it."
        )
        return

    url = settings.alert_webhook_url.strip()

    if not url:
        raise AlertConfigurationError(
            "ALERTS_ENABLED is true but ALERT_WEBHOOK_URL is not set.\n\n"
            "Set it to a URL that accepts a JSON POST - a Slack, Discord or "
            "Teams incoming webhook, or your own receiver - or set "
            "ALERTS_ENABLED=false to record incidents without notifying "
            "anyone."
        )

    parsed = urlparse(url)

    if parsed.scheme not in ("http", "https"):
        raise AlertConfigurationError(
            f"ALERT_WEBHOOK_URL has scheme {parsed.scheme!r}; it must be http "
            "or https."
        )

    if not parsed.netloc:
        raise AlertConfigurationError(
            f"ALERT_WEBHOOK_URL does not contain a host: {url!r}"
        )

    if parsed.scheme == "http":
        # Not refused: an internal relay on a trusted network is a reasonable
        # target. But an alert body names which service broke and how, which
        # is information worth protecting in transit.
        logger.warning(
            "ALERT_WEBHOOK_URL uses plain http, so alert contents travel "
            "unencrypted. Prefer https unless the receiver is on a trusted "
            "network."
        )


def summary_line(incident: Incident, endpoint: Endpoint, event: str) -> str:
    """One human sentence, for a chat client that renders only text.

    Written to be readable in a notification popup, which means the service
    name comes first - that is what the reader needs before deciding whether
    to care.
    """
    if event == AlertEvent.RESOLVED:
        duration = incident.duration_seconds
        if duration is None:
            return f"Recovered: {endpoint.name} is responding again."
        minutes = duration / 60
        length = (
            f"{duration:.0f} seconds" if duration < 90 else f"{minutes:.0f} minutes"
        )
        return f"Recovered: {endpoint.name} is responding again after {length}."

    return (
        f"Down: {endpoint.name} failed {incident.failure_count} consecutive "
        f"checks. {incident.title}"
    )


def build_payload(incident: Incident, endpoint: Endpoint, event: str) -> dict:
    """Build the body to POST.

    Carries both shapes on purpose. `text` is what Slack, Discord and Teams
    incoming webhooks render, so the common case works with no adapter. The
    structured fields beside it are what a real receiver wants, so nobody has
    to parse the sentence.

    The URL is sanitised exactly as it is for diagnosis: a query string can
    carry an API key, and an alert is the most widely distributed thing this
    application emits - it lands in a chat channel, which is usually readable
    by more people than the dashboard is.
    """
    return {
        "text": summary_line(incident, endpoint, event),
        "event": event,
        "incident": {
            "id": incident.id,
            "title": incident.title,
            "status": incident.status,
            "error_type": incident.error_type,
            "failure_count": incident.failure_count,
            "started_at": _iso(incident.started_at),
            "resolved_at": _iso(incident.resolved_at),
            "duration_seconds": incident.duration_seconds,
        },
        "endpoint": {
            "id": endpoint.id,
            "name": endpoint.name,
            "url": sanitize_url(endpoint.url),
        },
        "source": "apiwatch",
    }


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def enqueue(
    db: Session,
    incident: Incident,
    endpoint: Endpoint,
    event: str,
    *,
    now: datetime | None = None,
) -> Notification | None:
    """Queue an alert inside the caller's transaction.

    Does not commit, and does not send. The caller owns the transaction so
    that the incident and the obligation to announce it are written together
    or not at all.

    Returns None when alerting is disabled, so callers need no condition of
    their own - the decision lives in one place.
    """
    if not settings.alerts_enabled:
        return None

    if event not in AlertEvent.ALL:
        # A programming error, not a runtime condition, so it is loud.
        raise ValueError(f"Unknown alert event: {event!r}")

    now = now or utcnow()

    # incident.id is None for an incident added but not yet flushed. Flushing
    # here keeps the foreign key valid without committing, and matches what
    # record_check already does before evaluating incidents.
    if incident.id is None:
        db.flush()

    notification = Notification(
        incident_id=incident.id,
        event=event,
        payload=build_payload(incident, endpoint, event),
        status=DeliveryStatus.PENDING,
        created_at=now,
        next_attempt_at=now,
    )
    db.add(notification)

    logger.info(
        "Queued a %s alert for incident %s on endpoint %s.",
        event,
        incident.id,
        endpoint.id,
    )
    return notification


def due_notifications(db: Session, *, now: datetime | None = None, limit: int = 20):
    """Pending notifications whose next attempt time has arrived.

    Oldest first, so a backlog drains in the order things happened - an
    operator reading a recovered channel should see the outage before the
    recovery. Limited per pass so one large backlog cannot monopolise a tick.
    """
    now = now or utcnow()

    stmt = (
        select(Notification)
        .where(
            Notification.status == DeliveryStatus.PENDING,
            Notification.next_attempt_at <= now,
        )
        .order_by(Notification.created_at, Notification.id)
        .limit(limit)
    )
    return list(db.scalars(stmt))


def _backoff_for(attempts: int) -> int:
    index = min(attempts, len(BACKOFF_SECONDS)) - 1
    return BACKOFF_SECONDS[max(index, 0)]


def record_failure(
    notification: Notification, reason: str, *, now: datetime | None = None
) -> None:
    """Mark an attempt failed and schedule the next, or give up.

    Giving up marks the row `failed` rather than deleting it. A webhook that
    was misconfigured for a day then leaves a list of exactly which alerts
    nobody received, which is the question an operator asks afterwards.
    """
    now = now or utcnow()

    notification.attempts += 1
    notification.last_error = reason[:MAX_ERROR_CHARS]

    if notification.attempts >= settings.alert_max_attempts:
        notification.status = DeliveryStatus.FAILED
        logger.error(
            "Giving up on the %s alert for incident %s after %d attempts. "
            "Nobody was notified. Last error: %s",
            notification.event,
            notification.incident_id,
            notification.attempts,
            notification.last_error,
        )
        return

    delay = _backoff_for(notification.attempts)
    notification.next_attempt_at = now + timedelta(seconds=delay)

    logger.warning(
        "Alert delivery failed for incident %s (attempt %d): %s. Retrying in "
        "%ds.",
        notification.incident_id,
        notification.attempts,
        notification.last_error,
        delay,
    )


def record_success(notification: Notification, *, now: datetime | None = None) -> None:
    notification.attempts += 1
    notification.status = DeliveryStatus.SENT
    notification.delivered_at = now or utcnow()
    notification.last_error = None


async def deliver_one(
    notification: Notification,
    client: httpx.AsyncClient,
    *,
    now: datetime | None = None,
) -> bool:
    """Attempt one delivery. Returns whether it succeeded.

    Never raises. Every failure mode a webhook can present - unreachable,
    slow, 500, 404, a redirect loop - becomes a recorded failure and a
    scheduled retry, because an exception escaping here would propagate into
    the scheduler and stop monitoring.
    """
    url = settings.alert_webhook_url

    try:
        response = await client.post(
            url,
            json=notification.payload,
            timeout=settings.alert_timeout_seconds,
            headers={"User-Agent": settings.monitor_user_agent},
        )
    except httpx.TimeoutException:
        record_failure(
            notification,
            f"timed out after {settings.alert_timeout_seconds:.0f}s",
            now=now,
        )
        return False
    except httpx.HTTPError as error:
        record_failure(notification, f"{type(error).__name__}: {error}", now=now)
        return False
    except Exception as error:  # noqa: BLE001
        # Deliberately broad. A malformed URL or an unexpected client error
        # must not reach the scheduler, and "alerting broke monitoring" is the
        # one outcome this module exists to prevent.
        record_failure(
            notification, f"unexpected {type(error).__name__}: {error}", now=now
        )
        return False

    if response.is_success:
        record_success(notification, now=now)
        logger.info(
            "Delivered the %s alert for incident %s.",
            notification.event,
            notification.incident_id,
        )
        return True

    # A 4xx other than 408 or 429 will not succeed on retry - the receiver has
    # rejected the request itself - so attempts are exhausted immediately
    # rather than spending four retries confirming it.
    permanent = 400 <= response.status_code < 500 and response.status_code not in (
        408,
        429,
    )

    reason = f"HTTP {response.status_code}: {response.text[:MAX_ERROR_CHARS]}"

    if permanent:
        notification.attempts += 1
        notification.status = DeliveryStatus.FAILED
        notification.last_error = reason[:MAX_ERROR_CHARS]
        logger.error(
            "The webhook rejected the %s alert for incident %s with HTTP %d, "
            "which will not change on retry. Nobody was notified. Check "
            "ALERT_WEBHOOK_URL.",
            notification.event,
            notification.incident_id,
            response.status_code,
        )
        return False

    record_failure(notification, reason, now=now)
    return False


async def deliver_pending(
    db: Session,
    client: httpx.AsyncClient,
    *,
    now: datetime | None = None,
    limit: int = 20,
) -> tuple[int, int]:
    """Deliver everything due. Returns (delivered, failed).

    Commits once at the end rather than per notification: the rows are only
    ever touched by this one job, so a single commit is enough and keeps the
    write count down on a backlog.

    Deliveries are sequential rather than concurrent. A webhook receiver is
    usually one chat service, alert volume is low by construction - two events
    per incident - and ordering is more valuable than throughput here, since
    an outage message arriving after its recovery message is actively
    confusing.
    """
    if not settings.alerts_enabled:
        return 0, 0

    pending = due_notifications(db, now=now, limit=limit)
    if not pending:
        return 0, 0

    delivered = 0
    for notification in pending:
        if await deliver_one(notification, client, now=now):
            delivered += 1

    db.commit()
    return delivered, len(pending) - delivered


def undelivered_count(db: Session) -> int:
    """How many alerts are queued but not yet sent.

    Surfaced on the health endpoint. A number that only grows means the
    webhook is broken, and the point of this feature is that such a thing
    should not be silent.
    """
    return len(
        db.scalars(
            select(Notification.id).where(
                Notification.status == DeliveryStatus.PENDING
            )
        ).all()
    )


__all__ = [
    "AlertConfigurationError",
    "build_payload",
    "check_configuration",
    "deliver_one",
    "deliver_pending",
    "due_notifications",
    "enqueue",
    "summary_line",
    "undelivered_count",
]
