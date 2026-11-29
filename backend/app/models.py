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


class IncidentStatus:
    """Lifecycle states of an incident.

    OPEN and INVESTIGATING are both unresolved; the difference records whether
    a person has picked it up. Keeping them distinct means "nobody has looked
    at this yet" is answerable, which is the question that matters when
    several things are broken at once.
    """

    OPEN = "open"
    INVESTIGATING = "investigating"
    RESOLVED = "resolved"

    UNRESOLVED = (OPEN, INVESTIGATING)
    ALL = (OPEN, INVESTIGATING, RESOLVED)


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

    incidents: Mapped[list["Incident"]] = relationship(
        back_populates="endpoint",
        cascade="all, delete-orphan",
        passive_deletes=True,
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


class Incident(Base):
    """A period during which an endpoint was failing.

    An incident is not one failed check. It is opened only once an endpoint
    has failed a configured number of times in a row, because a single failed
    check is frequently a blip and an alert for every one of them is an alert
    people turn off.

    started_at is the time of the **first** failure in the run, not the time
    the threshold was crossed. The outage began when the endpoint started
    failing; the threshold is only when this system became confident enough to
    say so. Recording the later time would understate every outage by roughly
    the threshold times the interval.
    """

    __tablename__ = "incidents"

    id: Mapped[int] = mapped_column(primary_key=True)

    endpoint_id: Mapped[int] = mapped_column(
        ForeignKey("endpoints.id", ondelete="CASCADE")
    )

    title: Mapped[str] = mapped_column(String(200))

    status: Mapped[str] = mapped_column(
        String(20), default=IncidentStatus.OPEN, index=True
    )

    # The failure category seen most often during the incident. Stored rather
    # than recomputed so that the reason an incident was opened survives the
    # retention policy trimming its underlying check records.
    error_type: Mapped[str | None] = mapped_column(String(32), default=None)

    # When the endpoint first failed in this run, not when the threshold was
    # crossed. See the class docstring.
    started_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)

    last_failure_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)

    # Null while unresolved. Also the flag for "currently failing", which is
    # why queries filter on it rather than on status: status has two
    # unresolved values and this has one meaning.
    resolved_at: Mapped[datetime | None] = mapped_column(
        UtcDateTime, default=None
    )

    failure_count: Mapped[int] = mapped_column(Integer, default=1)

    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)

    endpoint: Mapped["Endpoint"] = relationship(back_populates="incidents")

    diagnoses: Mapped[list["Diagnosis"]] = relationship(
        back_populates="incident",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="Diagnosis.created_at.desc()",
    )

    __table_args__ = (
        # Every incident query either lists one endpoint's incidents or finds
        # the unresolved ones.
        Index("ix_incidents_endpoint_resolved", "endpoint_id", "resolved_at"),
    )

    @property
    def duration_seconds(self) -> float | None:
        """How long the outage lasted, or None while it continues.

        Measured to the recovery, not to the present moment: an ongoing
        incident has no duration yet, and returning a growing number would
        make the value depend on when it was read.
        """
        if self.resolved_at is None:
            return None
        return (self.resolved_at - self.started_at).total_seconds()

    @property
    def is_resolved(self) -> bool:
        return self.resolved_at is not None

    def __repr__(self) -> str:
        return (
            f"<Incident id={self.id} endpoint_id={self.endpoint_id} "
            f"status={self.status!r} failures={self.failure_count}>"
        )


class Diagnosis(Base):
    """A stored AI diagnosis of an incident.

    Kept as its own table rather than as columns on Incident, because an
    incident can be diagnosed more than once: once while it is ongoing and
    again after it resolves, when the recovery itself is evidence. Keeping
    every attempt makes it possible to see whether the second answer was
    better, which is the only way to tell whether the feature is working.

    The model and token counts are stored because this is the one feature that
    costs money per use, and a feature that spends money should be able to say
    what it spent and which model produced which answer.
    """

    __tablename__ = "diagnoses"

    id: Mapped[int] = mapped_column(primary_key=True)

    incident_id: Mapped[int] = mapped_column(
        ForeignKey("incidents.id", ondelete="CASCADE"), index=True
    )

    probable_cause: Mapped[str] = mapped_column(Text)
    category: Mapped[str] = mapped_column(String(48))
    confidence: Mapped[str] = mapped_column(String(16))
    reasoning: Mapped[str] = mapped_column(Text)

    recommended_actions: Mapped[list] = mapped_column(JSON, default=list)

    needs_more_data: Mapped[bool] = mapped_column(Boolean, default=False)

    # Which model answered, as reported by the provider rather than as
    # requested, so that a server-side fallback to a different model is
    # visible in the record instead of being silently misattributed.
    model: Mapped[str] = mapped_column(String(64))

    input_tokens: Mapped[int | None] = mapped_column(Integer, default=None)
    output_tokens: Mapped[int | None] = mapped_column(Integer, default=None)

    # The incident's failure count when this diagnosis was produced. Compared
    # against the incident's current count to decide whether the stored answer
    # still describes it, so that an unchanged incident is not re-diagnosed
    # and re-charged for an identical result.
    diagnosed_failure_count: Mapped[int] = mapped_column(Integer, default=0)

    checks_sampled: Mapped[int] = mapped_column(Integer, default=0)

    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow)

    incident: Mapped["Incident"] = relationship(back_populates="diagnoses")

    def __repr__(self) -> str:
        return (
            f"<Diagnosis id={self.id} incident_id={self.incident_id} "
            f"category={self.category!r} confidence={self.confidence!r}>"
        )
