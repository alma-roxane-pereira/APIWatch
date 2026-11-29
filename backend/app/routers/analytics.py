"""HTTP routes for analytics and the monitoring log."""

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import analytics
from ..db import get_db
from ..models import Endpoint, MonitoringResult
from ..schemas import (
    DegradationSignalRead,
    EndpointAnalyticsRead,
    MonitoringResultRead,
    OverviewRead,
    SlowestEndpointRead,
    TrendPointRead,
)

from ..security import require_user

router = APIRouter(
    prefix="/api", tags=["analytics"],
    # Attached to the router, not to individual routes: every route
    # here requires authentication, and listing it once means a route
    # added later cannot accidentally be left open.
    dependencies=[Depends(require_user)],
)

# Windows are bounded because every figure is computed over one. An unbounded
# window would scan the whole results table, which is the fastest-growing one.
WindowHours = Query(default=24, ge=1, le=720, description="Window in hours.")


@router.get("/analytics/overview", response_model=OverviewRead)
def get_overview(db: Session = Depends(get_db), hours: int = WindowHours):
    """Platform-wide figures for the top of the dashboard."""
    summary = analytics.overview(db, hours=hours)

    return OverviewRead(
        total_endpoints=summary.total_endpoints,
        active_endpoints=summary.active_endpoints,
        status_counts=summary.status_counts,
        total_checks=summary.uptime.total_checks,
        up_checks=summary.uptime.up_checks,
        down_checks=summary.uptime.down_checks,
        uptime_percent=summary.uptime.uptime_percent,
        average_response_ms=summary.latency.average_ms,
        minimum_response_ms=summary.latency.minimum_ms,
        maximum_response_ms=summary.latency.maximum_ms,
        latency_samples=summary.latency.samples,
        error_counts=summary.error_counts,
        window_hours=summary.window_hours,
        slowest_endpoints=[
            SlowestEndpointRead(
                endpoint_id=endpoint_id, name=name, average_response_ms=average
            )
            for endpoint_id, name, average in analytics.slowest_endpoints(
                db, hours=hours
            )
        ],
    )


@router.get("/endpoints/{endpoint_id}/analytics", response_model=EndpointAnalyticsRead)
def get_endpoint_analytics(
    endpoint_id: int,
    db: Session = Depends(get_db),
    hours: int = WindowHours,
    buckets: int = Query(
        default=analytics.DEFAULT_TREND_BUCKETS,
        ge=1,
        le=200,
        description="Number of points in the response-time trend.",
    ),
):
    """Availability, latency, failure breakdown and trend for one endpoint."""
    endpoint = db.get(Endpoint, endpoint_id)
    if endpoint is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Endpoint not found"
        )

    summary = analytics.summarize_endpoint(db, endpoint, hours=hours)
    trend = analytics.response_time_trend(
        db, endpoint_id, hours=hours, buckets=buckets
    )
    degradation = analytics.detect_degradation(db, endpoint_id)

    return EndpointAnalyticsRead(
        endpoint_id=endpoint.id,
        name=endpoint.name,
        url=endpoint.url,
        last_status=endpoint.last_status,
        total_checks=summary.uptime.total_checks,
        up_checks=summary.uptime.up_checks,
        down_checks=summary.uptime.down_checks,
        uptime_percent=summary.uptime.uptime_percent,
        average_response_ms=summary.latency.average_ms,
        minimum_response_ms=summary.latency.minimum_ms,
        maximum_response_ms=summary.latency.maximum_ms,
        latency_samples=summary.latency.samples,
        error_counts=summary.error_counts,
        consecutive_failures=analytics.count_consecutive_failures(db, endpoint_id),
        window_hours=hours,
        trend=[
            TrendPointRead(
                start=point.start,
                end=point.end,
                checks=point.checks,
                average_ms=point.average_ms,
                failures=point.failures,
            )
            for point in trend
        ],
        degradation=DegradationSignalRead(
            baseline_average_ms=degradation.baseline_average_ms,
            recent_average_ms=degradation.recent_average_ms,
            change_percent=degradation.change_percent,
            is_degrading=degradation.is_degrading,
            reason=degradation.reason,
        ),
    )


@router.get("/logs", response_model=list[MonitoringResultRead])
def get_logs(
    db: Session = Depends(get_db),
    endpoint_id: int | None = Query(default=None),
    result: str | None = Query(default=None, description="Filter by health status."),
    error_type: str | None = Query(default=None),
    status_code: int | None = Query(default=None, ge=100, le=599),
    limit: int = Query(default=100, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
):
    """The monitoring log across every endpoint, most recent first.

    Filters compose, so a developer can narrow to one endpoint's timeouts
    without reading the whole log. Paginated and capped for the same reason as
    the per-endpoint history: this table grows faster than any other.
    """
    stmt = (
        select(MonitoringResult)
        .order_by(MonitoringResult.checked_at.desc(), MonitoringResult.id.desc())
        .limit(limit)
        .offset(offset)
    )

    if endpoint_id is not None:
        stmt = stmt.where(MonitoringResult.endpoint_id == endpoint_id)
    if result is not None:
        stmt = stmt.where(MonitoringResult.result == result)
    if error_type is not None:
        stmt = stmt.where(MonitoringResult.error_type == error_type)
    if status_code is not None:
        stmt = stmt.where(MonitoringResult.status_code == status_code)

    return db.scalars(stmt).all()
