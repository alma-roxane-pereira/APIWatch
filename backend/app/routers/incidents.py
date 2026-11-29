"""HTTP routes for incidents."""

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import diagnosis as diagnosis_service
from .. import incidents as incident_service
from ..db import get_db
from ..models import Diagnosis, Incident, IncidentStatus, MonitoringResult
from ..schemas import (
    DiagnosisRead,
    IncidentDetailRead,
    IncidentRead,
    IncidentUpdate,
    MonitoringResultRead,
)

from ..config import settings
from ..rate_limit import FixedWindowLimiter, enforce
from ..security import CurrentUser, require_user

# Diagnosis is the one route that spends money, so it carries an explicit
# ceiling in addition to the reuse of unchanged answers.
diagnose_limiter = FixedWindowLimiter(
    limit=settings.diagnose_limit_per_hour,
    window_seconds=3600,
    name="diagnoses",
)

router = APIRouter(
    prefix="/api/incidents", tags=["incidents"],
    # Attached to the router, not to individual routes: every route
    # here requires authentication, and listing it once means a route
    # added later cannot accidentally be left open.
    dependencies=[Depends(require_user)],
)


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


def _latest_diagnosis(db: Session, incident_id: int) -> Diagnosis | None:
    """The most recent stored diagnosis for an incident, if any."""
    stmt = (
        select(Diagnosis)
        .where(Diagnosis.incident_id == incident_id)
        .order_by(Diagnosis.created_at.desc(), Diagnosis.id.desc())
    )
    return db.scalars(stmt).first()


def _diagnosis_to_read(record: Diagnosis, incident: Incident) -> DiagnosisRead:
    """Build the response, computing staleness against the live incident."""
    return DiagnosisRead(
        id=record.id,
        incident_id=record.incident_id,
        probable_cause=record.probable_cause,
        category=record.category,
        confidence=record.confidence,
        reasoning=record.reasoning,
        recommended_actions=list(record.recommended_actions or []),
        needs_more_data=record.needs_more_data,
        model=record.model,
        input_tokens=record.input_tokens,
        output_tokens=record.output_tokens,
        checks_sampled=record.checks_sampled,
        created_at=record.created_at,
        is_stale=diagnosis_service.is_stale(
            incident, record.created_at, record.diagnosed_failure_count
        ),
    )


@router.get("/{incident_id}/diagnosis", response_model=DiagnosisRead)
def get_diagnosis(incident_id: int, db: Session = Depends(get_db)):
    """The stored diagnosis for an incident.

    Separate from the POST so that a page can display an existing diagnosis
    without triggering a paid call by loading. A GET that silently spent money
    would be a trap for any client that retries or prefetches.
    """
    incident = _get_or_404(db, incident_id)

    record = _latest_diagnosis(db, incident_id)
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="This incident has not been diagnosed.",
        )
    return _diagnosis_to_read(record, incident)


@router.post("/{incident_id}/diagnose", response_model=DiagnosisRead)
def diagnose_incident(
    incident_id: int,
    user: CurrentUser,
    db: Session = Depends(get_db),
    force: bool = Query(
        default=False,
        description=(
            "Re-run the analysis even when a current diagnosis exists. Each "
            "run costs money, so the default reuses an unchanged answer."
        ),
    ),
):
    """Analyse an incident and store the result.

    An existing diagnosis is reused unless the incident has changed since it
    was produced, or `force` is set. The call is billed per use and is not
    deterministic, so re-running it on an unchanged incident would spend money
    to obtain a differently worded version of the same answer.

    Returns 503 when the analysis provider is unavailable, with a reason and
    whether retrying could help. It does not fabricate a diagnosis and does
    not return a success containing nothing.
    """
    incident = _get_or_404(db, incident_id)

    # Enforced after the 404, so allowance cannot be spent by guessing ids,
    # and before the provider call, which is the expensive part.
    #
    # Reuse of an unchanged answer is checked after this, so a cached hit also
    # consumes allowance. That is deliberate: the limit bounds how often this
    # route can be hammered at all, not only how often it reaches a provider.
    enforce(diagnose_limiter, f"diagnose:{user}")

    existing = _latest_diagnosis(db, incident_id)
    if existing is not None and not force:
        stale = diagnosis_service.is_stale(
            incident, existing.created_at, existing.diagnosed_failure_count
        )
        if not stale:
            return _diagnosis_to_read(existing, incident)

    evidence = diagnosis_service.build_evidence(db, incident)
    outcome = diagnosis_service.diagnose(evidence)

    if isinstance(outcome, diagnosis_service.DiagnosisUnavailable):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "reason": outcome.reason,
                "detail": outcome.detail,
                "is_retryable": outcome.is_retryable,
            },
        )

    parsed, model_used = outcome

    record = Diagnosis(
        incident_id=incident.id,
        probable_cause=parsed.probable_cause,
        category=parsed.category,
        confidence=parsed.confidence,
        reasoning=parsed.reasoning,
        recommended_actions=list(parsed.recommended_actions),
        needs_more_data=parsed.needs_more_data,
        model=model_used,
        checks_sampled=evidence["checks_sampled"],
        diagnosed_failure_count=incident.failure_count,
    )
    db.add(record)
    db.commit()

    return _diagnosis_to_read(record, incident)
