"""Incident detection and lifecycle.

An incident groups a run of consecutive failures into one thing a developer
can act on. The alternative, treating every failed check as an event, produces
one notification per interval for the whole duration of an outage, which is
how alerting systems get muted.

Three rules define the lifecycle, and each is a judgment call rather than a
fact, so they are stated here rather than left to be inferred from the code.

**Opening.** An incident opens when an endpoint has failed `threshold` times
in a row. A single failed check is often a blip: a dropped packet, a restart, a
brief rate limit. Waiting for a run trades a little detection latency for a
large reduction in noise.

**Start time.** `started_at` is the timestamp of the *first* failure in the
run, not of the check that crossed the threshold. The outage began when the
endpoint began failing; the threshold is merely when this system became
confident. Recording the later time would understate every outage by roughly
the threshold multiplied by the interval.

**Resolution.** One successful check resolves an incident, where success means
anything that is not a failure, including degraded. Requiring a run of
successes before declaring recovery would hold incidents open after the
service was demonstrably answering again, and a service that is flapping is
better described by a series of short incidents than by one long one that
quietly spans the working periods.
"""

from __future__ import annotations

import logging
from collections import Counter
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import alerting
from .config import settings
from .models import (
    AlertEvent,
    Endpoint,
    ErrorType,
    HealthStatus,
    Incident,
    IncidentStatus,
    MonitoringResult,
    utcnow,
)

logger = logging.getLogger(__name__)

# Readable phrasing for an incident title. A title is read in a list, often
# before anything else, so it should name the symptom rather than the code.
ERROR_SUMMARIES = {
    ErrorType.TIMEOUT: "is not responding within its timeout",
    ErrorType.DNS_FAILURE: "has a hostname that cannot be resolved",
    ErrorType.CONNECTION_ERROR: "is refusing connections",
    ErrorType.SSL_ERROR: "has a certificate problem",
    ErrorType.TOO_MANY_REDIRECTS: "is redirecting repeatedly",
    ErrorType.HTTP_CLIENT_ERROR: "is returning a client error",
    ErrorType.HTTP_SERVER_ERROR: "is returning a server error",
    ErrorType.UNEXPECTED_STATUS: "is returning an unexpected status",
    ErrorType.BLOCKED_DESTINATION: "resolves to a destination that is not permitted",
    ErrorType.INVALID_URL: "has a URL that cannot be requested",
    ErrorType.REQUEST_ERROR: "could not be requested",
    ErrorType.INTERNAL_ERROR: "could not be checked",
}


def find_unresolved(db: Session, endpoint_id: int) -> Incident | None:
    """Return the endpoint's unresolved incident, if it has one.

    Filtered on resolved_at rather than on status, because status has two
    unresolved values, open and investigating, while resolved_at has exactly
    one meaning. A query written against status would have to remember both
    and would silently miss investigating incidents if it did not.
    """
    stmt = (
        select(Incident)
        .where(Incident.endpoint_id == endpoint_id)
        .where(Incident.resolved_at.is_(None))
        .order_by(Incident.started_at.desc())
    )
    return db.scalars(stmt).first()


def recent_failure_run(
    db: Session, endpoint_id: int, limit: int = 100
) -> list[MonitoringResult]:
    """The unbroken run of failures ending at the most recent check.

    Returned oldest first, so the first element is where the outage started.
    An empty list means the latest check did not fail.

    Bounded, because a run longer than this is already far past any sensible
    threshold and the extra rows would not change any decision.
    """
    stmt = (
        select(MonitoringResult)
        .where(MonitoringResult.endpoint_id == endpoint_id)
        .order_by(MonitoringResult.checked_at.desc(), MonitoringResult.id.desc())
        .limit(limit)
    )

    run: list[MonitoringResult] = []
    for result in db.scalars(stmt).all():
        if result.result != HealthStatus.FAILED:
            break
        run.append(result)

    run.reverse()
    return run


def build_title(endpoint: Endpoint, error_type: str | None) -> str:
    """A one-line description naming the symptom.

    Truncated to the column width rather than relying on the database to
    reject or silently cut it.
    """
    summary = ERROR_SUMMARIES.get(error_type or "", "is failing its health check")
    return f"{endpoint.name} {summary}"[:200]


def dominant_error_type(results: list[MonitoringResult]) -> str | None:
    """The failure category seen most often in a run.

    An outage can produce a mixture, for instance timeouts while a service is
    overloaded followed by connection errors once it stops accepting
    connections. The most frequent category is the better single summary, and
    the full breakdown remains available from the incident's results.
    """
    counts = Counter(
        result.error_type for result in results if result.error_type is not None
    )
    if not counts:
        return None
    return counts.most_common(1)[0][0]


def open_or_update(
    db: Session,
    endpoint: Endpoint,
    *,
    threshold: int | None = None,
    now: datetime | None = None,
) -> Incident | None:
    """Open an incident, or update the one already open, after a failed check.

    Returns the incident if one is now open, or None when the failure run is
    still shorter than the threshold.

    Does not commit. The caller owns the transaction, so that a check result
    and the incident it causes are written together: a result recorded without
    its incident would leave the two permanently inconsistent.
    """
    threshold = threshold or settings.incident_failure_threshold
    now = now or utcnow()

    run = recent_failure_run(db, endpoint.id)
    if not run:
        return None

    existing = find_unresolved(db, endpoint.id)

    if existing is not None:
        existing.failure_count = len(run)
        existing.last_failure_at = run[-1].checked_at
        # Recomputed on each failure: the character of an outage can change
        # as it progresses, and the title should follow.
        error_type = dominant_error_type(run)
        if error_type != existing.error_type:
            existing.error_type = error_type
            existing.title = build_title(endpoint, error_type)
        return existing

    if len(run) < threshold:
        return None

    error_type = dominant_error_type(run)
    incident = Incident(
        endpoint_id=endpoint.id,
        title=build_title(endpoint, error_type),
        status=IncidentStatus.OPEN,
        error_type=error_type,
        # The first failure in the run, not now.
        started_at=run[0].checked_at,
        last_failure_at=run[-1].checked_at,
        failure_count=len(run),
        created_at=now,
    )
    db.add(incident)

    logger.warning(
        "Incident opened for endpoint %s after %d consecutive failures: %s",
        endpoint.id,
        len(run),
        incident.title,
    )

    # Queued in this transaction, so the incident and the obligation to
    # announce it are committed together. Only on the branch that creates one:
    # the branch above updates an incident already open, and re-announcing it
    # on every subsequent failed check is how alerting gets muted.
    alerting.enqueue(db, incident, endpoint, AlertEvent.OPENED, now=now)

    return incident


def resolve(
    db: Session,
    endpoint: Endpoint,
    *,
    recovered_at: datetime | None = None,
) -> Incident | None:
    """Resolve the endpoint's unresolved incident after a successful check.

    Returns the incident that was resolved, or None if there was none.

    Resolves an investigating incident as well as an open one. Recovery is an
    observation about the service, not about whether somebody was looking at
    it.

    Does not commit, for the same reason as open_or_update.
    """
    incident = find_unresolved(db, endpoint.id)
    if incident is None:
        return None

    incident.resolved_at = recovered_at or utcnow()
    incident.status = IncidentStatus.RESOLVED

    logger.info(
        "Incident %s resolved for endpoint %s after %.0f seconds",
        incident.id,
        endpoint.id,
        incident.duration_seconds or 0,
    )

    # The recovery alert matters as much as the outage one: an unclosed alert
    # leaves people assuming something is still broken.
    alerting.enqueue(
        db, incident, endpoint, AlertEvent.RESOLVED, now=incident.resolved_at
    )

    return incident


def update_for_check(
    db: Session,
    endpoint: Endpoint,
    result: str,
    *,
    checked_at: datetime | None = None,
) -> Incident | None:
    """Advance incident state for one recorded check.

    Called from record_check rather than from each of its callers. A scheduled
    check and a manually triggered one must produce identical incident
    behaviour, and routing both through the single place that persists a
    result is what guarantees that no path can forget. The same reasoning put
    the URL policy behind one function called from every write path.

    A degraded check counts as a success here, consistent with the uptime
    calculation: the endpoint answered correctly, and an incident describes an
    endpoint that is not answering.
    """
    if result == HealthStatus.FAILED:
        return open_or_update(db, endpoint, now=checked_at)
    return resolve(db, endpoint, recovered_at=checked_at)


def set_status(incident: Incident, status: str, *, now: datetime | None = None) -> None:
    """Apply a manual status change, keeping resolved_at consistent.

    status and resolved_at could disagree if either were set alone, so both
    are changed here. Reopening clears the recovery time, because an incident
    that is unresolved has not recovered and a stale timestamp would appear in
    every duration figure.
    """
    if status not in IncidentStatus.ALL:
        raise ValueError(f"Unknown incident status: {status!r}")

    now = now or utcnow()

    if status == IncidentStatus.RESOLVED:
        # An incident cannot recover before it began, so the start is the
        # earliest admissible recovery time. Without this floor a clock that
        # has stepped backwards, or an incident whose start was recorded from
        # a check timestamp ahead of the local clock, yields a negative
        # duration, and a negative outage length is not a value any caller
        # can do anything sensible with.
        incident.resolved_at = incident.resolved_at or max(now, incident.started_at)
    else:
        incident.resolved_at = None

    incident.status = status
