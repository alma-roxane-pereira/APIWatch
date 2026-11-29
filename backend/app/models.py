"""SQLAlchemy table definitions.

These classes describe what is stored in the database. They are deliberately
separate from the Pydantic schemas in schemas.py, which describe what crosses
the HTTP boundary: an endpoint's headers may contain credentials that are
stored here but must never be serialised into a response.
"""

from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base


def utcnow() -> datetime:
    """Return the current time as a timezone-aware UTC datetime.

    All stored timestamps are UTC-aware. Mixing naive and aware datetimes
    raises TypeError on comparison, and the scheduler compares timestamps on
    every pass.
    """
    return datetime.now(timezone.utc)


class HealthStatus:
    """Health classifications for a monitored endpoint."""

    UNKNOWN = "unknown"
    OPERATIONAL = "operational"
    DEGRADED = "degraded"
    FAILED = "failed"


class Endpoint(Base):
    """An API endpoint registered for monitoring."""

    __tablename__ = "endpoints"

    id: Mapped[int] = mapped_column(primary_key=True)

    name: Mapped[str] = mapped_column(String(100))
    url: Mapped[str] = mapped_column(String(2048))
    method: Mapped[str] = mapped_column(String(10), default="GET")

    # Stored as JSON because both are small, schemaless and read as a whole.
    # The defaults are callables: a bare mutable default would be created once
    # at import and shared by every row.
    headers: Mapped[dict | None] = mapped_column(JSON, default=None)
    request_body: Mapped[str | None] = mapped_column(Text, default=None)

    timeout_seconds: Mapped[int] = mapped_column(Integer, default=10)
    interval_seconds: Mapped[int] = mapped_column(Integer, default=300)

    # A list rather than a single value: an HTTP 404 is a correct response for
    # some endpoints, so what counts as healthy is configuration, not a rule.
    expected_status_codes: Mapped[list] = mapped_column(
        JSON, default=lambda: [200]
    )

    # Above this response time a successful check is classified as degraded.
    latency_threshold_ms: Mapped[int] = mapped_column(Integer, default=1000)

    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    # The scheduler selects work with this column: it looks for active
    # endpoints whose next_check_at has passed. Indexed because that query runs
    # on every scheduler tick.
    next_check_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )

    last_status: Mapped[str] = mapped_column(
        String(20), default=HealthStatus.UNKNOWN
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )

    def __repr__(self) -> str:
        return f"<Endpoint id={self.id} name={self.name!r} url={self.url!r}>"
