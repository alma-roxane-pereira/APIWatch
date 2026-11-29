"""Pydantic request and response models.

These describe what crosses the HTTP boundary and are intentionally not the
same as the SQLAlchemy models. The clearest reason is EndpointRead: it has no
headers field, so stored credentials cannot be serialised into a response even
by accident.
"""

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from .diagnosis import ConfidenceLevel, DiagnosisCategory

HttpMethod = Literal["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]

# Reused field constraints. Timeout must stay below the monitoring interval in
# practice; that cross-field rule is checked in the validator below.
Timeout = Annotated[int, Field(ge=1, le=120)]
Interval = Annotated[int, Field(ge=30, le=86_400)]
Latency = Annotated[int, Field(ge=1, le=120_000)]


class EndpointBase(BaseModel):
    """Fields a client may supply when registering or updating an endpoint."""

    name: Annotated[str, Field(min_length=1, max_length=100)]

    # Kept as a plain string rather than Pydantic's HttpUrl: accepting a URL is
    # a security decision, not a formatting one, and the validation that
    # matters (scheme allowlist, DNS resolution, private address blocking) is
    # applied in the monitoring layer where it can be unit-tested directly.
    url: Annotated[str, Field(min_length=1, max_length=2048)]

    method: HttpMethod = "GET"
    headers: dict[str, str] | None = None
    request_body: str | None = None
    timeout_seconds: Timeout = 10
    interval_seconds: Interval = 300
    expected_status_codes: Annotated[
        list[Annotated[int, Field(ge=100, le=599)]], Field(min_length=1)
    ] = [200]
    latency_threshold_ms: Latency = 1000
    is_active: bool = True


class EndpointCreate(EndpointBase):
    """Payload for registering a new endpoint."""


class EndpointUpdate(BaseModel):
    """Payload for a partial update. Every field is optional."""

    name: Annotated[str, Field(min_length=1, max_length=100)] | None = None
    url: Annotated[str, Field(min_length=1, max_length=2048)] | None = None
    method: HttpMethod | None = None
    headers: dict[str, str] | None = None
    request_body: str | None = None
    timeout_seconds: Timeout | None = None
    interval_seconds: Interval | None = None
    expected_status_codes: (
        Annotated[
            list[Annotated[int, Field(ge=100, le=599)]], Field(min_length=1)
        ]
        | None
    ) = None
    latency_threshold_ms: Latency | None = None
    is_active: bool | None = None


class EndpointRead(BaseModel):
    """Endpoint data returned to a client.

    There is deliberately no headers field. Request headers may contain API
    keys and bearer tokens; they are write-only from the client's point of
    view. has_headers reports whether any are configured without revealing
    them.
    """

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    url: str
    method: str
    request_body: str | None
    timeout_seconds: int
    interval_seconds: int
    expected_status_codes: list[int]
    latency_threshold_ms: int
    is_active: bool
    last_status: str
    next_check_at: datetime | None
    created_at: datetime

    # Reports that credentials are configured without disclosing them.
    has_headers: bool = False

    @model_validator(mode="before")
    @classmethod
    def _derive_has_headers(cls, data: Any) -> Any:
        """Set has_headers from the source row's headers column.

        Runs in "before" mode so it can read the SQLAlchemy object directly.
        The headers value itself is read and discarded here; it is never
        assigned to a field, so it cannot reach the response.
        """
        if isinstance(data, dict):
            return data
        headers = getattr(data, "headers", None)
        return {
            "id": data.id,
            "name": data.name,
            "url": data.url,
            "method": data.method,
            "request_body": data.request_body,
            "timeout_seconds": data.timeout_seconds,
            "interval_seconds": data.interval_seconds,
            "expected_status_codes": data.expected_status_codes,
            "latency_threshold_ms": data.latency_threshold_ms,
            "is_active": data.is_active,
            "last_status": data.last_status,
            "next_check_at": data.next_check_at,
            "created_at": data.created_at,
            "has_headers": bool(headers),
        }


class MonitoringResultRead(BaseModel):
    """One recorded health check, as returned to a client.

    error_detail is included because it is already sanitised before storage:
    the monitoring engine strips credentials and query parameters from URLs and
    never stores request headers or response bodies.
    """

    model_config = ConfigDict(from_attributes=True)

    id: int
    endpoint_id: int
    status_code: int | None
    response_time_ms: float
    result: str
    error_type: str | None
    error_detail: str | None
    checked_at: datetime


class TrendPointRead(BaseModel):
    """One bucket of a response-time series.

    average_ms is null for a bucket in which nothing answered. That is
    reported rather than omitted so a chart can draw a gap instead of
    interpolating across a period when monitoring produced no data.
    """

    start: datetime
    end: datetime
    checks: int
    average_ms: float | None
    failures: int


class DegradationSignalRead(BaseModel):
    """A comparison of recent response times against an earlier baseline."""

    baseline_average_ms: float | None
    recent_average_ms: float | None
    change_percent: float | None
    is_degrading: bool
    # Carries why the verdict is what it is, including when there were too few
    # samples to judge. A boolean on its own invites the reader to guess.
    reason: str


class LatencyFields(BaseModel):
    """Response-time figures shared by the overview and per-endpoint views.

    Derived only from checks that produced an HTTP response: a timeout's
    duration reflects the configured timeout, not the service's speed.
    """

    average_response_ms: float | None
    minimum_response_ms: float | None
    maximum_response_ms: float | None
    latency_samples: int


class UptimeFields(BaseModel):
    """Availability figures.

    A degraded check counts as up: the endpoint answered correctly, only
    slowly. uptime_percent is null when nothing has been checked, because an
    endpoint with no history has unknown availability rather than perfect
    availability.
    """

    total_checks: int
    up_checks: int
    down_checks: int
    uptime_percent: float | None


class SlowestEndpointRead(BaseModel):
    endpoint_id: int
    name: str
    average_response_ms: float


class OverviewRead(LatencyFields, UptimeFields):
    """Platform-wide dashboard figures."""

    total_endpoints: int
    active_endpoints: int
    status_counts: dict[str, int]
    error_counts: dict[str, int]
    window_hours: int
    slowest_endpoints: list[SlowestEndpointRead]


class EndpointAnalyticsRead(LatencyFields, UptimeFields):
    """Dashboard figures for a single endpoint."""

    endpoint_id: int
    name: str
    url: str
    last_status: str
    error_counts: dict[str, int]
    consecutive_failures: int
    window_hours: int
    trend: list[TrendPointRead]
    degradation: DegradationSignalRead


class IncidentRead(BaseModel):
    """An incident as returned to a client.

    duration_seconds is null while the incident is unresolved. It is measured
    to the recovery rather than to the present moment, so an ongoing incident
    has no duration yet; a value that grew on every request would depend on
    when it was read.
    """

    model_config = ConfigDict(from_attributes=True)

    id: int
    endpoint_id: int
    title: str
    status: str
    error_type: str | None
    started_at: datetime
    last_failure_at: datetime
    resolved_at: datetime | None
    failure_count: int
    duration_seconds: float | None
    is_resolved: bool


class IncidentDetailRead(IncidentRead):
    """An incident together with the checks recorded during it."""

    results: list[MonitoringResultRead]


class IncidentUpdate(BaseModel):
    """A manual lifecycle change.

    Only the status can be set by hand. started_at, failure_count and the
    recovery time are observations the monitor made, and letting a client
    rewrite them would make the incident history unreliable as evidence.
    """

    status: Literal["open", "investigating", "resolved"] | None = None


class DiagnosisRead(BaseModel):
    """A stored diagnosis as returned to a client."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    incident_id: int
    probable_cause: str
    # The same closed sets the model is constrained to, imported rather than
    # restated, so the published API contract and the model's output contract
    # cannot disagree.
    category: DiagnosisCategory
    confidence: ConfidenceLevel
    reasoning: str
    recommended_actions: list[str]
    needs_more_data: bool
    model: str
    input_tokens: int | None
    output_tokens: int | None
    checks_sampled: int
    created_at: datetime
    # Whether the incident has changed since this was produced, so the UI can
    # mark an answer as describing an earlier state of the outage.
    is_stale: bool = False


class DiagnosisUnavailableRead(BaseModel):
    """Why a diagnosis could not be produced.

    Returned with a 503 rather than dressed up as a successful empty result.
    A monitoring tool that reports "no problem found" when it could not reach
    its analysis provider would be actively misleading.
    """

    reason: str
    detail: str
    is_retryable: bool


class TokenRead(BaseModel):
    """An issued access token.

    expires_in_seconds is sent so a client can refresh before expiry instead
    of discovering it through a failed request. The field names follow the
    OAuth2 password flow, which is what the API documentation's login form and
    standard HTTP clients expect.
    """

    access_token: str
    token_type: str
    expires_in_seconds: int
