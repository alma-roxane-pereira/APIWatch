"""HTTP routes for managing monitored endpoints."""

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import Endpoint
from ..schemas import EndpointCreate, EndpointRead, EndpointUpdate

router = APIRouter(prefix="/api/endpoints", tags=["endpoints"])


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
    for field, value in payload.model_dump(exclude_unset=True).items():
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
