"""Uptime, latency and trend calculations over recorded monitoring results.

Every function here reads the monitoring history and derives numbers from it.
Nothing in this module performs a check or decides what a check means; it only
summarises what was already observed.

Two definitions drive everything below, and both are judgment calls rather
than facts, so they are stated once here instead of being implied by the SQL.

**What counts as "up".** A degraded check counts as up. The endpoint answered
correctly, it was merely slow, and an uptime figure that treated slowness as
an outage would report a service as down while it was still serving every
request. Slowness is reported separately through the latency figures and the
degraded count.

**Which checks count toward latency.** Only checks that produced an HTTP
response. A timeout contributes its full timeout duration, and a refused
connection contributes almost nothing; averaging either into a latency figure
describes the failure rather than the service's speed. Failures are counted in
the uptime figure instead, which is where they belong.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session

from .models import Endpoint, HealthStatus, MonitoringResult, utcnow

# Statuses that mean the endpoint answered acceptably.
UP_STATUSES = (HealthStatus.OPERATIONAL, HealthStatus.DEGRADED)

# A trend series is bucketed rather than returned point by point: a chart
# cannot usefully draw thousands of points, and the buckets are what makes the
# series size independent of the monitoring interval.
DEFAULT_TREND_BUCKETS = 24

# Upper bound on rows read when building a trend, so one endpoint with a very
# short interval and a long window cannot load an unbounded result set.
MAX_TREND_ROWS = 5000


@dataclass(frozen=True)
class LatencyStats:
    """Response-time figures over checks that produced a response."""

    samples: int
    average_ms: float | None
    minimum_ms: float | None
    maximum_ms: float | None


@dataclass(frozen=True)
class UptimeStats:
    """Availability figures over every recorded check in the window."""

    total_checks: int
    up_checks: int
    down_checks: int

    @property
    def uptime_percent(self) -> float | None:
        """Percentage of checks in which the endpoint answered acceptably.

        None rather than 100 when nothing has been checked yet. An endpoint
        with no history has unknown availability, and reporting a figure of
        100% for it would be a claim the data does not support.
        """
        if self.total_checks == 0:
            return None
        return round(self.up_checks / self.total_checks * 100, 3)


@dataclass(frozen=True)
class TrendPoint:
    """One bucket of a response-time series."""

    start: datetime
    end: datetime
    checks: int
    average_ms: float | None
    failures: int


@dataclass(frozen=True)
class DegradationSignal:
    """A comparison of recent response times against an earlier baseline."""

    baseline_average_ms: float | None
    recent_average_ms: float | None
    change_percent: float | None
    is_degrading: bool
    reason: str


@dataclass(frozen=True)
class EndpointSummary:
    """Everything the dashboard shows for one endpoint."""

    endpoint_id: int
    name: str
    url: str
    last_status: str
    uptime: UptimeStats
    latency: LatencyStats
    error_counts: dict[str, int] = field(default_factory=dict)


def _window_start(hours: int, now: datetime | None = None) -> datetime:
    return (now or utcnow()) - timedelta(hours=hours)


def _in_window(stmt: Select, since: datetime) -> Select:
    return stmt.where(MonitoringResult.checked_at >= since)


def uptime_for(
    db: Session, endpoint_id: int, *, hours: int = 24, now: datetime | None = None
) -> UptimeStats:
    """Availability for one endpoint over the given window."""
    since = _window_start(hours, now)

    stmt = _in_window(
        select(MonitoringResult.result, func.count())
        .where(MonitoringResult.endpoint_id == endpoint_id)
        .group_by(MonitoringResult.result),
        since,
    )

    counts = dict(db.execute(stmt).all())
    return _uptime_from_counts(counts)


def _uptime_from_counts(counts: dict[str, int]) -> UptimeStats:
    """Build uptime figures from a mapping of result to count."""
    total = sum(counts.values())
    up = sum(counts.get(status, 0) for status in UP_STATUSES)
    return UptimeStats(total_checks=total, up_checks=up, down_checks=total - up)


def latency_for(
    db: Session, endpoint_id: int, *, hours: int = 24, now: datetime | None = None
) -> LatencyStats:
    """Response-time figures for one endpoint over the given window.

    Restricted to checks with a status code, for the reason given in this
    module's docstring: a timeout's duration describes the timeout setting,
    not the service.
    """
    since = _window_start(hours, now)

    stmt = _in_window(
        select(
            func.count(MonitoringResult.id),
            func.avg(MonitoringResult.response_time_ms),
            func.min(MonitoringResult.response_time_ms),
            func.max(MonitoringResult.response_time_ms),
        )
        .where(MonitoringResult.endpoint_id == endpoint_id)
        .where(MonitoringResult.status_code.is_not(None)),
        since,
    )

    samples, average, minimum, maximum = db.execute(stmt).one()

    return LatencyStats(
        samples=samples or 0,
        average_ms=round(average, 2) if average is not None else None,
        minimum_ms=round(minimum, 2) if minimum is not None else None,
        maximum_ms=round(maximum, 2) if maximum is not None else None,
    )


def error_counts_for(
    db: Session, endpoint_id: int, *, hours: int = 24, now: datetime | None = None
) -> dict[str, int]:
    """How many failures of each category occurred, most frequent first.

    This is what makes a failure actionable: twenty timeouts and twenty HTTP
    500s are the same uptime figure and completely different investigations.
    """
    since = _window_start(hours, now)

    stmt = _in_window(
        select(MonitoringResult.error_type, func.count())
        .where(MonitoringResult.endpoint_id == endpoint_id)
        .where(MonitoringResult.error_type.is_not(None))
        .group_by(MonitoringResult.error_type),
        since,
    )

    counts = {error_type: count for error_type, count in db.execute(stmt).all()}
    return dict(sorted(counts.items(), key=lambda item: item[1], reverse=True))


def summarize_endpoint(
    db: Session,
    endpoint: Endpoint,
    *,
    hours: int = 24,
    now: datetime | None = None,
) -> EndpointSummary:
    """Collect every figure the dashboard shows for one endpoint."""
    return EndpointSummary(
        endpoint_id=endpoint.id,
        name=endpoint.name,
        url=endpoint.url,
        last_status=endpoint.last_status,
        uptime=uptime_for(db, endpoint.id, hours=hours, now=now),
        latency=latency_for(db, endpoint.id, hours=hours, now=now),
        error_counts=error_counts_for(db, endpoint.id, hours=hours, now=now),
    )


def response_time_trend(
    db: Session,
    endpoint_id: int,
    *,
    hours: int = 24,
    buckets: int = DEFAULT_TREND_BUCKETS,
    now: datetime | None = None,
) -> list[TrendPoint]:
    """Average response time per time bucket across the window.

    Bucketing is done in Python rather than with a database date function
    because those functions differ between SQLite and PostgreSQL, and this
    calculation should not have to change when the database does. The row
    count is bounded instead.

    Every bucket is returned, including empty ones. A chart needs a continuous
    axis: silently dropping quiet periods would compress a gap in monitoring
    into a straight line and hide it.
    """
    if buckets < 1:
        raise ValueError("buckets must be at least 1")

    now = now or utcnow()
    since = now - timedelta(hours=hours)
    bucket_span = timedelta(hours=hours) / buckets

    stmt = (
        select(
            MonitoringResult.checked_at,
            MonitoringResult.response_time_ms,
            MonitoringResult.status_code,
            MonitoringResult.result,
        )
        .where(MonitoringResult.endpoint_id == endpoint_id)
        .where(MonitoringResult.checked_at >= since)
        .order_by(MonitoringResult.checked_at)
        .limit(MAX_TREND_ROWS)
    )
    rows = db.execute(stmt).all()

    # Four parallel series, because a check can belong to more than one of
    # them. A failed check that returned an HTTP status counts as a check, as
    # a failure, and as a latency sample, so counting checks as the sum of the
    # others would count it twice.
    counts = [0] * buckets
    totals = [0.0] * buckets
    samples = [0] * buckets
    failures = [0] * buckets

    for checked_at, response_time_ms, status_code, result in rows:
        offset = (checked_at - since) / bucket_span
        index = min(int(offset), buckets - 1)
        if index < 0:
            continue

        counts[index] += 1

        if result == HealthStatus.FAILED:
            failures[index] += 1

        # Consistent with latency_for: only checks that produced a response
        # contribute to an average response time.
        if status_code is not None:
            totals[index] += response_time_ms
            samples[index] += 1

    points = []
    for index in range(buckets):
        start = since + bucket_span * index
        points.append(
            TrendPoint(
                start=start,
                end=start + bucket_span,
                checks=counts[index],
                average_ms=(
                    round(totals[index] / samples[index], 2)
                    if samples[index]
                    else None
                ),
                failures=failures[index],
            )
        )

    return points


def detect_degradation(
    db: Session,
    endpoint_id: int,
    *,
    recent_hours: int = 1,
    baseline_hours: int = 24,
    threshold_percent: float = 25.0,
    minimum_samples: int = 5,
    now: datetime | None = None,
) -> DegradationSignal:
    """Compare recent response times against an earlier baseline.

    The baseline window ends where the recent window begins, so the two never
    overlap. Comparing a recent average against a baseline that contains it
    would dilute the very change being looked for, and a large enough recent
    period would mask itself.

    A minimum sample count is required on both sides. Without it, a single
    slow request in a quiet hour reads as a 300% regression, and an alert that
    fires on one sample is an alert people learn to ignore.

    This is intentionally a threshold comparison rather than anomaly
    detection: it is explainable, it has no training period, and its failure
    modes are obvious. A statistical approach can replace it later without
    changing anything that calls this.
    """
    now = now or utcnow()
    recent_start = now - timedelta(hours=recent_hours)
    baseline_start = recent_start - timedelta(hours=baseline_hours)

    def average_between(start: datetime, end: datetime) -> tuple[int, float | None]:
        stmt = (
            select(func.count(MonitoringResult.id), func.avg(MonitoringResult.response_time_ms))
            .where(MonitoringResult.endpoint_id == endpoint_id)
            .where(MonitoringResult.status_code.is_not(None))
            .where(MonitoringResult.checked_at >= start)
            .where(MonitoringResult.checked_at < end)
        )
        count, average = db.execute(stmt).one()
        return count or 0, average

    baseline_count, baseline_average = average_between(baseline_start, recent_start)
    recent_count, recent_average = average_between(recent_start, now)

    rounded_baseline = (
        round(baseline_average, 2) if baseline_average is not None else None
    )
    rounded_recent = round(recent_average, 2) if recent_average is not None else None

    if baseline_count < minimum_samples or recent_count < minimum_samples:
        return DegradationSignal(
            baseline_average_ms=rounded_baseline,
            recent_average_ms=rounded_recent,
            change_percent=None,
            is_degrading=False,
            reason=(
                "Not enough samples to compare: "
                f"{baseline_count} baseline and {recent_count} recent, "
                f"{minimum_samples} of each required."
            ),
        )

    # Guaranteed non-None: a positive sample count means avg returned a value.
    assert baseline_average is not None and recent_average is not None

    if baseline_average == 0:
        return DegradationSignal(
            baseline_average_ms=rounded_baseline,
            recent_average_ms=rounded_recent,
            change_percent=None,
            is_degrading=False,
            reason="Baseline average is zero, so a percentage change is undefined.",
        )

    change = (recent_average - baseline_average) / baseline_average * 100
    degrading = change >= threshold_percent

    return DegradationSignal(
        baseline_average_ms=rounded_baseline,
        recent_average_ms=rounded_recent,
        change_percent=round(change, 2),
        is_degrading=degrading,
        reason=(
            f"Average response time changed by {change:.1f}%, from "
            f"{baseline_average:.0f} ms to {recent_average:.0f} ms"
            + (
                f", at or above the {threshold_percent:.0f}% threshold."
                if degrading
                else f", below the {threshold_percent:.0f}% threshold."
            )
        ),
    )


@dataclass(frozen=True)
class Overview:
    """Platform-wide figures for the top of the dashboard."""

    total_endpoints: int
    active_endpoints: int
    status_counts: dict[str, int]
    uptime: UptimeStats
    latency: LatencyStats
    error_counts: dict[str, int]
    window_hours: int


def overview(
    db: Session, *, hours: int = 24, now: datetime | None = None
) -> Overview:
    """Aggregate figures across every endpoint.

    Computed with grouped queries rather than by summarising each endpoint in
    turn. Looping would issue a query per endpoint, which is the N+1 pattern
    and the usual reason a dashboard becomes slow once it holds real data.
    """
    since = _window_start(hours, now)

    total_endpoints = db.scalar(select(func.count(Endpoint.id))) or 0
    active_endpoints = (
        db.scalar(
            select(func.count(Endpoint.id)).where(Endpoint.is_active.is_(True))
        )
        or 0
    )

    status_rows = db.execute(
        select(Endpoint.last_status, func.count()).group_by(Endpoint.last_status)
    ).all()
    status_counts = {status: count for status, count in status_rows}
    # Reported for every status, so the dashboard does not have to decide what
    # a missing key means.
    for status in (
        HealthStatus.OPERATIONAL,
        HealthStatus.DEGRADED,
        HealthStatus.FAILED,
        HealthStatus.UNKNOWN,
    ):
        status_counts.setdefault(status, 0)

    result_rows = db.execute(
        _in_window(
            select(MonitoringResult.result, func.count()).group_by(
                MonitoringResult.result
            ),
            since,
        )
    ).all()
    uptime = _uptime_from_counts({result: count for result, count in result_rows})

    samples, average, minimum, maximum = db.execute(
        _in_window(
            select(
                func.count(MonitoringResult.id),
                func.avg(MonitoringResult.response_time_ms),
                func.min(MonitoringResult.response_time_ms),
                func.max(MonitoringResult.response_time_ms),
            ).where(MonitoringResult.status_code.is_not(None)),
            since,
        )
    ).one()

    error_rows = db.execute(
        _in_window(
            select(MonitoringResult.error_type, func.count())
            .where(MonitoringResult.error_type.is_not(None))
            .group_by(MonitoringResult.error_type),
            since,
        )
    ).all()
    error_counts = dict(
        sorted(
            ((error, count) for error, count in error_rows),
            key=lambda item: item[1],
            reverse=True,
        )
    )

    return Overview(
        total_endpoints=total_endpoints,
        active_endpoints=active_endpoints,
        status_counts=status_counts,
        uptime=uptime,
        latency=LatencyStats(
            samples=samples or 0,
            average_ms=round(average, 2) if average is not None else None,
            minimum_ms=round(minimum, 2) if minimum is not None else None,
            maximum_ms=round(maximum, 2) if maximum is not None else None,
        ),
        error_counts=error_counts,
        window_hours=hours,
    )


def slowest_endpoints(
    db: Session, *, hours: int = 24, limit: int = 5, now: datetime | None = None
) -> list[tuple[int, str, float]]:
    """Endpoints with the highest average response time, slowest first.

    Returns (endpoint_id, name, average_ms). One grouped query joined to the
    endpoints table, rather than a query per endpoint.
    """
    since = _window_start(hours, now)

    stmt = (
        select(
            Endpoint.id,
            Endpoint.name,
            func.avg(MonitoringResult.response_time_ms).label("average"),
        )
        .join(MonitoringResult, MonitoringResult.endpoint_id == Endpoint.id)
        .where(MonitoringResult.status_code.is_not(None))
        .where(MonitoringResult.checked_at >= since)
        .group_by(Endpoint.id, Endpoint.name)
        .order_by(func.avg(MonitoringResult.response_time_ms).desc())
        .limit(limit)
    )

    return [
        (endpoint_id, name, round(average, 2))
        for endpoint_id, name, average in db.execute(stmt).all()
    ]


def count_consecutive_failures(db: Session, endpoint_id: int) -> int:
    """How many checks have failed in an unbroken run up to the latest one.

    This is the signal incident detection uses on day 5: a single failure may
    be a blip, while several in a row is an outage. Counted here because it is
    derived from history like every other figure in this module.

    Only a bounded number of recent rows are examined; a run longer than that
    is already far past any sensible incident threshold.
    """
    stmt = (
        select(MonitoringResult.result)
        .where(MonitoringResult.endpoint_id == endpoint_id)
        .order_by(MonitoringResult.checked_at.desc(), MonitoringResult.id.desc())
        .limit(100)
    )

    streak = 0
    for (result,) in db.execute(stmt).all():
        if result != HealthStatus.FAILED:
            break
        streak += 1
    return streak


def error_type_histogram(results: list[MonitoringResult]) -> dict[str, int]:
    """Count error types in an already-loaded list of results.

    A convenience for callers that hold rows in memory, such as the diagnostic
    module, which needs the same breakdown without issuing another query.
    """
    return dict(
        Counter(
            result.error_type for result in results if result.error_type is not None
        )
    )
