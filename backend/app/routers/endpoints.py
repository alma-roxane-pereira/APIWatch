"""HTTP routes for managing monitored endpoints."""

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import Endpoint, MonitoringResult
from ..monitoring import get_http_client, perform_check, record_check
from ..schemas import (
    EndpointCreate,
    EndpointRead,
    EndpointUpdate,
    MonitoringResultRead,
)
from ..url_policy import DestinationNotAllowed, validate_destination

from ..config import settings
from ..rate_limit import FixedWindowLimiter, enforce
from ..security import CurrentUser, require_user

# A manual check makes an outbound HTTP request, so it is limited to stop
# APIWatch being used to direct traffic at a third party.
check_limiter = FixedWindowLimiter(
    limit=settings.check_limit_per_minute,
    window_seconds=60,
    name="manual checks",
)

router = APIRouter(
    prefix="/api/endpoints", tags=["endpoints"],
    # Attached to the router, not to individual routes: every route
    # here requires authentication, and listing it once means a route
    # added later cannot accidentally be left open.
    dependencies=[Depends(require_user)],
)


def _ensure_destination_allowed(url: str) -> None:
    """Reject a URL APIWatch may not send requests to.

    Called from every path that can set or change an endpoint's URL. A guard
    applied only on creation is no guard at all: an attacker would register a
    public URL and then change it to an internal one, so create and update
    must both pass through here.

    Validation is not done in the Pydantic schema because it performs DNS
    resolution. Resolution is I/O, can be slow, and its outcome is not a
    property of the string, so it does not belong in a type.
    """
    try:
        validate_destination(url)
    except DestinationNotAllowed as exc:
        raise HTTPException(
            # 422 written numerically because the Starlette constant for it was
            # renamed from UNPROCESSABLE_ENTITY to UNPROCESSABLE_CONTENT, and
            # the number is stable where the constant name is not.
            status_code=422,
            detail=[
                {
                    "loc": ["body", "url"],
                    "msg": str(exc),
                    "type": f"url_policy.{exc.code}",
                }
            ],
        ) from exc


def _get_or_404(db: Session, endpoint_id: int) -> Endpoint:
    """Fetch an endpoint by id or raise 404.

    Ownership checks belong here once authentication exists: the lookup must
    filter by the current user so that one user cannot read another's endpoint
    by guessing its id.
    """
    endpoint = db.get(Endpoint, endpoint_id)
    if endpoint is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Endpoint not found"
        )
    return endpoint


@router.post("", response_model=EndpointRead, status_code=status.HTTP_201_CREATED)
def create_endpoint(payload: EndpointCreate, db: Session = Depends(get_db)):
    """Register a new endpoint for monitoring."""
    _ensure_destination_allowed(payload.url)

    endpoint = Endpoint(**payload.model_dump())
    db.add(endpoint)
    db.commit()
    return endpoint


@router.get("", response_model=list[EndpointRead])
def list_endpoints(db: Session = Depends(get_db)):
    """Return all registered endpoints, newest first."""
    stmt = select(Endpoint).order_by(Endpoint.created_at.desc())
    return db.scalars(stmt).all()


@router.get("/{endpoint_id}", response_model=EndpointRead)
def get_endpoint(endpoint_id: int, db: Session = Depends(get_db)):
    """Return a single endpoint."""
    return _get_or_404(db, endpoint_id)


@router.patch("/{endpoint_id}", response_model=EndpointRead)
def update_endpoint(
    endpoint_id: int, payload: EndpointUpdate, db: Session = Depends(get_db)
):
    """Apply a partial update to an endpoint.

    exclude_unset distinguishes a field the client omitted from a field the
    client explicitly set to null, so omitted fields keep their stored values.
    """
    endpoint = _get_or_404(db, endpoint_id)
    changes = payload.model_dump(exclude_unset=True)

    # Revalidated whenever the URL is part of the update, for the reason given
    # on _ensure_destination_allowed.
    if "url" in changes:
        _ensure_destination_allowed(changes["url"])

    for field, value in changes.items():
        setattr(endpoint, field, value)
    db.commit()
    return endpoint


@router.delete("/{endpoint_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_endpoint(endpoint_id: int, db: Session = Depends(get_db)):
    """Delete an endpoint and its configuration."""
    endpoint = _get_or_404(db, endpoint_id)
    db.delete(endpoint)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{endpoint_id}/check",
    response_model=MonitoringResultRead,
    status_code=status.HTTP_201_CREATED,
)
async def trigger_check(
    endpoint_id: int,
    user: CurrentUser,
    db: Session = Depends(get_db),
    client: httpx.AsyncClient = Depends(get_http_client),
):
    """Run a health check immediately and return its result.

    The same engine used by the scheduler performs the check, so a manual
    check and a scheduled one cannot disagree. It also advances the endpoint's
    next scheduled check, which means a user repeatedly pressing this cannot
    make the endpoint be checked more often than its interval allows.

    This endpoint causes the server to send a request to a user-supplied
    address on demand, so it needs rate limiting before deployment. That is
    recorded as outstanding work rather than left unsaid.
    """
    # Keyed by user, so one caller cannot consume another's allowance.
    # On a single-account instance that is the same as a global limit,
    # but the key stays meaningful if accounts are ever added.
    enforce(check_limiter, f"check:{user}")

    endpoint = _get_or_404(db, endpoint_id)
    outcome = await perform_check(client, endpoint)
    return record_check(db, endpoint, outcome)


@router.get("/{endpoint_id}/history", response_model=list[MonitoringResultRead])
def get_history(
    endpoint_id: int,
    db: Session = Depends(get_db),
    limit: int = Query(default=100, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    result: str | None = Query(
        default=None,
        description="Filter to one health status, such as failed.",
    ),
):
    """Return an endpoint's monitoring history, most recent first.

    Results accumulate quickly, so this is paginated and capped. An unbounded
    history query is the first thing to become slow as the table grows.
    """
    _get_or_404(db, endpoint_id)

    stmt = (
        select(MonitoringResult)
        .where(MonitoringResult.endpoint_id == endpoint_id)
        .order_by(MonitoringResult.checked_at.desc(), MonitoringResult.id.desc())
        .limit(limit)
        .offset(offset)
    )
    if result is not None:
        stmt = stmt.where(MonitoringResult.result == result)

    return db.scalars(stmt).all()
