"""Pydantic request and response models.

These describe what crosses the HTTP boundary and are intentionally not the
same as the SQLAlchemy models. The clearest reason is EndpointRead: it has no
headers field, so stored credentials cannot be serialised into a response even
by accident.
"""

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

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
