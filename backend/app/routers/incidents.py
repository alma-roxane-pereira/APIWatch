"""HTTP routes for incidents."""

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import incidents as incident_service
from ..db import get_db
from ..models import Incident, IncidentStatus, MonitoringResult
from ..schemas import (
    IncidentDetailRead,
    IncidentRead,
    IncidentUpdate,
    MonitoringResultRead,
)

router = APIRouter(prefix="/api/incidents", tags=["incidents"])


def _get_or_404(db: Session, incident_id: int) -> Incident:
    """Fetch an incident or raise 404.

    Ownership filtering belongs here once authentication exists, for the same
    reason it belongs in the endpoints router: one lookup means no route can
    forget it.
    """
    incident = db.get(Incident, incident_id)
    if incident is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Incident not found"
        )
    return incident


def _to_read(incident: Incident) -> IncidentRead:
    """Build the response model, including the derived duration."""
    return IncidentRead(
        id=incident.id,
        endpoint_id=incident.endpoint_id,
        title=incident.title,
        status=incident.status,
        error_type=incident.error_type,
        started_at=incident.started_at,
        last_failure_at=incident.last_failure_at,
        resolved_at=incident.resolved_at,
        failure_count=incident.failure_count,
        duration_seconds=incident.duration_seconds,
        is_resolved=incident.is_resolved,
    )


@router.get("", response_model=list[IncidentRead])
def list_incidents(
    db: Session = Depends(get_db),
    endpoint_id: int | None = Query(default=None),
    status_filter: str | None = Query(
        default=None,
        alias="status",
        description="Filter by lifecycle state.",
    ),
    unresolved_only: bool = Query(
        default=False,
        description="Return only incidents that have not recovered.",
    ),
    limit: int = Query(default=100, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
):
    """Incidents, most recently started first.

    unresolved_only is offered separately from the status filter because
    "still broken" spans two states, open and investigating. A caller wanting
    everything currently failing would otherwise have to know that and make
    two requests.
    """
    if status_filter is not None and status_filter not in IncidentStatus.ALL:
        raise HTTPException(
            status_code=422,
            detail=[
                {
                    "loc": ["query", "status"],
                    "msg": f"Must be one of {', '.join(IncidentStatus.ALL)}.",
                    "type": "value_error",
                }
            ],
        )

    stmt = (
        select(Incident)
        .order_by(Incident.started_at.desc(), Incident.id.desc())
        .limit(limit)
        .offset(offset)
    )

    if endpoint_id is not None:
        stmt = stmt.where(Incident.endpoint_id == endpoint_id)
    if status_filter is not None:
        stmt = stmt.where(Incident.status == status_filter)
    if unresolved_only:
        stmt = stmt.where(Incident.resolved_at.is_(None))

    return [_to_read(incident) for incident in db.scalars(stmt).all()]


@router.get("/{incident_id}", response_model=IncidentDetailRead)
def get_incident(
    incident_id: int,
    db: Session = Depends(get_db),
    results_limit: int = Query(default=50, ge=1, le=500),
):
    """One incident with the checks recorded during it.

    The checks are bounded by the incident's own window rather than by a plain
    recency limit, so a long-resolved incident still shows the failures that
    belong to it rather than whatever happened most recently.
    """
    incident = _get_or_404(db, incident_id)

    stmt = (
        select(MonitoringResult)
        .where(MonitoringResult.endpoint_id == incident.endpoint_id)
        .where(MonitoringResult.checked_at >= incident.started_at)
        .order_by(MonitoringResult.checked_at.desc(), MonitoringResult.id.desc())
        .limit(results_limit)
    )
    if incident.resolved_at is not None:
        stmt = stmt.where(MonitoringResult.checked_at <= incident.resolved_at)

    results = db.scalars(stmt).all()

    base = _to_read(incident)
    return IncidentDetailRead(
        **base.model_dump(),
        results=[MonitoringResultRead.model_validate(row) for row in results],
    )


@router.patch("/{incident_id}", response_model=IncidentRead)
def update_incident(
    incident_id: int,
    payload: IncidentUpdate,
    db: Session = Depends(get_db),
):
    """Change an incident's lifecycle state by hand.

    Intended for marking an incident as being investigated, and for closing
    one the monitor cannot observe recovering, such as an endpoint that was
    deliberately retired.

    The change goes through the service rather than assigning the column, so
    that status and resolved_at cannot disagree.
    """
    incident = _get_or_404(db, incident_id)

    if payload.status is not None:
        try:
            incident_service.set_status(incident, payload.status)
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail=[
                    {
                        "loc": ["body", "status"],
                        "msg": str(exc),
                        "type": "value_error",
                    }
                ],
            ) from exc

    db.commit()
    return _to_read(incident)
