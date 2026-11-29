"""SQLAlchemy table definitions.

These classes describe what is stored in the database. They are deliberately
separate from the Pydantic schemas in schemas.py, which describe what crosses
the HTTP boundary: an endpoint's headers may contain credentials that are
stored here but must never be serialised into a response.
"""

from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base, UtcDateTime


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


class ErrorType:
    """Why a check did not succeed.

    These categories exist because "failed" on its own is not actionable. A
    DNS failure, an expired certificate and an HTTP 500 call for completely
    different investigation, and the diagnostic module later reasons over this
    field rather than over free text.
    """

    # The request never produced an HTTP response.
    TIMEOUT = "timeout"
    DNS_FAILURE = "dns_failure"
    CONNECTION_ERROR = "connection_error"
    SSL_ERROR = "ssl_error"
    TOO_MANY_REDIRECTS = "too_many_redirects"
    REQUEST_ERROR = "request_error"

    # A response arrived but was not acceptable for this endpoint.
    HTTP_CLIENT_ERROR = "http_client_error"
    HTTP_SERVER_ERROR = "http_server_error"
    UNEXPECTED_STATUS = "unexpected_status"

    # The check was not attempted or failed for an unanticipated reason.
    INVALID_URL = "invalid_url"
    BLOCKED_DESTINATION = "blocked_destination"
    INTERNAL_ERROR = "internal_error"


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
        UtcDateTime, default=utcnow, index=True
    )

    last_status: Mapped[str] = mapped_column(
        String(20), default=HealthStatus.UNKNOWN
    )

    created_at: Mapped[datetime] = mapped_column(
        UtcDateTime, default=utcnow
    )

    results: Mapped[list["MonitoringResult"]] = relationship(
        back_populates="endpoint",
        # Deleting an endpoint discards its history. The alternative is to
        # deactivate rather than delete, which the API can offer separately;
        # orphaned result rows serve no purpose.
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    def __repr__(self) -> str:
        return f"<Endpoint id={self.id} name={self.name!r} url={self.url!r}>"


class MonitoringResult(Base):
    """The outcome of one health check against one endpoint."""

    __tablename__ = "monitoring_results"

    id: Mapped[int] = mapped_column(primary_key=True)

    # Not indexed on its own: the composite index below leads with this
    # column, and a B-tree serves prefix lookups, so a separate index would
    # only add write cost to the fastest-growing table.
    endpoint_id: Mapped[int] = mapped_column(
        ForeignKey("endpoints.id", ondelete="CASCADE")
    )

    # Null when the request produced no HTTP response at all.
    status_code: Mapped[int | None] = mapped_column(Integer, default=None)

    # Measured with a monotonic clock, so it is unaffected by system clock
    # changes during the request.
    response_time_ms: Mapped[float] = mapped_column()

    result: Mapped[str] = mapped_column(String(20))

    error_type: Mapped[str | None] = mapped_column(String(32), default=None)

    # A short, sanitised description for a developer reading the log. Request
    # headers and response bodies are never stored here: headers may carry
    # credentials, and bodies may carry user data that must not be retained or
    # sent to a third party.
    error_detail: Mapped[str | None] = mapped_column(String(500), default=None)

    checked_at: Mapped[datetime] = mapped_column(
        UtcDateTime, default=utcnow, index=True
    )

    endpoint: Mapped["Endpoint"] = relationship(back_populates="results")

    __table_args__ = (
        # Every analytics and history query filters by endpoint and orders by
        # time, which this composite index serves directly. Results accumulate
        # faster than any other table, so this is the one index that matters.
        Index("ix_results_endpoint_checked", "endpoint_id", "checked_at"),
    )

    def __repr__(self) -> str:
        return (
            f"<MonitoringResult endpoint_id={self.endpoint_id} "
            f"result={self.result!r} status={self.status_code}>"
        )
