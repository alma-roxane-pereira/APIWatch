"""The monitoring engine: performing one health check and recording it.

Two responsibilities are kept apart here.

perform_check talks to the network and returns a plain result object. It never
touches the database, and it never raises for an unhealthy endpoint, because a
failing endpoint is the normal case this system exists to observe.

record_check writes an outcome to the database and advances the endpoint's
schedule. It never talks to the network.

The separation is what makes the engine testable: perform_check can be driven
by a mock transport with no server running, and record_check can be driven by
a constructed outcome with no network at all.
"""

from __future__ import annotations

import logging
import ssl
import time
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import urlsplit, urlunsplit

import httpx
from sqlalchemy.orm import Session

from . import incidents
from .config import settings
from .health import classify_result
from .models import Endpoint, ErrorType, HealthStatus, MonitoringResult, utcnow
from .url_policy import DestinationNotAllowed, validate_destination

logger = logging.getLogger(__name__)

# A monitor must not be harmed by what it monitors. Response bodies are never
# needed, so reading is capped: without a limit, one endpoint returning a very
# large body would consume the monitor's memory.
MAX_RESPONSE_BYTES = 64 * 1024

# Error messages are truncated before storage to bound the column.
MAX_ERROR_DETAIL = 500


def build_client() -> httpx.AsyncClient:
    """Construct the HTTP client used for monitoring requests.

    One place builds the client so that a scheduled check and a manually
    triggered one behave identically. Per-request timeouts come from each
    endpoint's own configuration, so no client-level timeout is set here.

    Certificate verification is left on. A monitor that ignored certificate
    errors could not detect an expired certificate, which is one of the
    failures it most needs to catch.
    """
    return httpx.AsyncClient(
        headers={"User-Agent": settings.monitor_user_agent},
        verify=True,
        limits=httpx.Limits(
            max_connections=settings.max_concurrent_checks,
            max_keepalive_connections=settings.max_concurrent_checks,
        ),
    )


async def get_http_client() -> AsyncGenerator[httpx.AsyncClient, None]:
    """FastAPI dependency yielding a monitoring HTTP client.

    Injected rather than constructed inside the route so that tests can
    substitute a mock transport and exercise the manual-check endpoint without
    any network access.
    """
    async with build_client() as client:
        yield client


@dataclass(frozen=True)
class CheckOutcome:
    """What one check observed. Contains facts, not interpretation."""

    status_code: int | None
    response_time_ms: float
    result: str
    error_type: str | None = None
    error_detail: str | None = None


def sanitize_url(url: str) -> str:
    """Strip credentials and query parameters from a URL before logging it.

    Secrets reach logs through URLs more often than through headers: tokens
    appear as query parameters and as userinfo in the authority. Neither is
    needed to identify which endpoint a message refers to.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<unparsable url>"

    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"

    redacted_query = "?<redacted>" if parts.query else ""
    return urlunsplit((parts.scheme, host, parts.path, "", "")) + redacted_query


def _detail(message: str, url: str) -> str:
    """Build a short, sanitised error detail for storage."""
    text = f"{message} ({sanitize_url(url)})" if url else message
    return text[:MAX_ERROR_DETAIL]


def _error_type_for_status(status_code: int) -> str:
    """Categorise a response that arrived but was not acceptable."""
    if 500 <= status_code <= 599:
        return ErrorType.HTTP_SERVER_ERROR
    if 400 <= status_code <= 499:
        return ErrorType.HTTP_CLIENT_ERROR
    return ErrorType.UNEXPECTED_STATUS


def _classify_transport_error(exc: Exception) -> str:
    """Categorise a failure that produced no HTTP response.

    Order matters, because httpx's exception classes form a hierarchy and the
    narrower cases are subclasses of the broader ones.
    """
    if isinstance(exc, httpx.TooManyRedirects):
        return ErrorType.TOO_MANY_REDIRECTS

    if isinstance(exc, httpx.TimeoutException):
        return ErrorType.TIMEOUT

    if isinstance(exc, httpx.ConnectError):
        # httpx reports DNS resolution failures and TLS failures as
        # ConnectError, so the underlying cause has to be inspected to tell
        # them apart. The TLS case is detected from the wrapped exception; the
        # DNS case has no distinct exception type and is matched on message
        # text, which is a heuristic and may need adjusting per platform.
        if isinstance(exc.__cause__, ssl.SSLError):
            return ErrorType.SSL_ERROR

        message = str(exc).lower()
        dns_markers = (
            "getaddrinfo",
            "name or service not known",
            "nodename nor servname",
            "temporary failure in name resolution",
            "no address associated with hostname",
        )
        if any(marker in message for marker in dns_markers):
            return ErrorType.DNS_FAILURE

        return ErrorType.CONNECTION_ERROR

    if isinstance(exc, httpx.ProtocolError):
        return ErrorType.CONNECTION_ERROR

    if isinstance(exc, (httpx.InvalidURL, httpx.UnsupportedProtocol)):
        return ErrorType.INVALID_URL

    if isinstance(exc, httpx.RequestError):
        return ErrorType.REQUEST_ERROR

    return ErrorType.INTERNAL_ERROR


async def perform_check(
    client: httpx.AsyncClient, endpoint: Endpoint
) -> CheckOutcome:
    """Send one request to an endpoint and report what happened.

    This function does not raise for an unhealthy endpoint. Timeouts, refused
    connections and server errors are all expected observations, and turning
    them into exceptions would mean the caller had to treat this system's
    normal output as an error path.

    Elapsed time is measured with perf_counter, a monotonic clock, so a system
    clock adjustment during the request cannot produce a negative or wildly
    wrong duration.
    """
    # Revalidated here, immediately before the request, and not only when the
    # endpoint was registered. A hostname's DNS record can change after
    # registration to point at an internal address, so a one-time check at
    # registration would be bypassable by anyone who controls their own DNS.
    #
    # This narrows that window rather than closing it: the client resolves the
    # name again when it connects. Closing it entirely requires connecting to
    # the validated address rather than to the name.
    try:
        validate_destination(endpoint.url)
    except DestinationNotAllowed as exc:
        logger.warning(
            "Refusing to check endpoint %s: %s", endpoint.id, exc
        )
        return CheckOutcome(
            status_code=None,
            response_time_ms=0.0,
            result=HealthStatus.FAILED,
            error_type=ErrorType.BLOCKED_DESTINATION,
            error_detail=_detail(str(exc), endpoint.url),
        )

    started = time.perf_counter()

    def elapsed_ms() -> float:
        return (time.perf_counter() - started) * 1000

    try:
        request = client.build_request(
            endpoint.method,
            endpoint.url,
            headers=endpoint.headers or None,
            content=endpoint.request_body,
            timeout=endpoint.timeout_seconds,
        )

        # Redirects are not followed. A redirect names a different destination
        # from the one whose safety was validated, so following one would let a
        # monitored host send the monitor somewhere it was never permitted to
        # reach. An endpoint that legitimately redirects can list 301 or 302
        # among its expected status codes.
        response = await client.send(request, stream=True, follow_redirects=False)

        try:
            # The body is read and discarded so the measured duration covers
            # the full transfer rather than only the headers. Reading stops at
            # the cap.
            read = 0
            async for chunk in response.aiter_bytes():
                read += len(chunk)
                if read >= MAX_RESPONSE_BYTES:
                    break
        finally:
            await response.aclose()

        duration = elapsed_ms()
        status = response.status_code

        result = classify_result(
            status_code=status,
            response_time_ms=duration,
            expected_status_codes=endpoint.expected_status_codes,
            latency_threshold_ms=endpoint.latency_threshold_ms,
        )

        if result == HealthStatus.FAILED:
            error_type = _error_type_for_status(status)
            error_detail = _detail(
                f"HTTP {status} is not an expected status", endpoint.url
            )
        else:
            error_type = None
            error_detail = None

        return CheckOutcome(
            status_code=status,
            response_time_ms=duration,
            result=result,
            error_type=error_type,
            error_detail=error_detail,
        )

    except Exception as exc:
        # Deliberately broad. This coroutine runs for every endpoint on every
        # scheduler pass, and an unanticipated exception escaping here would
        # stop checks for every other endpoint. The error is categorised,
        # recorded and logged instead.
        duration = elapsed_ms()
        error_type = _classify_transport_error(exc)

        if error_type == ErrorType.INTERNAL_ERROR:
            logger.exception("Unexpected error checking endpoint %s", endpoint.id)

        return CheckOutcome(
            status_code=None,
            response_time_ms=duration,
            result=HealthStatus.FAILED,
            error_type=error_type,
            error_detail=_detail(f"{type(exc).__name__}: {exc}", endpoint.url),
        )


def record_check(
    db: Session, endpoint: Endpoint, outcome: CheckOutcome
) -> MonitoringResult:
    """Persist an outcome, advance the schedule, and update incident state.

    next_check_at is set relative to the current time rather than to its
    previous value. Advancing from the previous value would make a monitor
    that fell behind, after a restart or a long outage, try to catch up by
    firing a burst of checks for every interval it missed.

    Incident evaluation happens here rather than in each caller. A scheduled
    check and a manually triggered one must produce identical incident
    behaviour, and putting it in the one function that persists a result is
    what makes it impossible for a call path to forget. The URL policy is
    structured the same way and for the same reason.

    The result row, the endpoint's new status and any incident change are
    committed together in one transaction. Committing separately would allow a
    recorded failure with no incident, or an incident referring to a check
    that was never stored.
    """
    record = MonitoringResult(
        endpoint_id=endpoint.id,
        status_code=outcome.status_code,
        response_time_ms=outcome.response_time_ms,
        result=outcome.result,
        error_type=outcome.error_type,
        error_detail=outcome.error_detail,
    )
    db.add(record)

    endpoint.last_status = outcome.result
    endpoint.next_check_at = utcnow() + timedelta(seconds=endpoint.interval_seconds)

    # Flushed before evaluating, so that the incident logic sees this check in
    # the failure run it queries. Without the flush the newest result would be
    # pending in the session and invisible to the query, and the run would be
    # one check short on every evaluation.
    db.flush()

    incidents.update_for_check(
        db, endpoint, outcome.result, checked_at=record.checked_at
    )

    db.commit()
    return record


def purge_old_results(db: Session, *, retention_days: int | None = None) -> int:
    """Delete monitoring results older than the retention window.

    Returns how many rows were removed.

    Without this, checks accumulate forever: a single endpoint at a sixty
    second interval produces roughly 43,000 rows a month, and the analytics
    queries scan a window of that table on every dashboard load. A retention
    policy is what keeps the cost of running this flat rather than growing.

    Incidents are deliberately **not** purged. They are small, they are the
    historical record a developer actually wants months later, and an incident
    whose checks have aged out still carries its own summary: the title, the
    dominant error type, the failure count and the duration are stored on the
    incident itself precisely so that it survives this. The diagnosis detail
    view says so when it finds no checks in an incident's window.

    A retention_days of 0 disables purging, for an instance that wants to keep
    everything and manage disk space itself.
    """
    if retention_days is None:
        retention_days = settings.retention_days

    if retention_days <= 0:
        return 0

    cutoff = utcnow() - timedelta(days=retention_days)

    # Expressed as a bulk delete rather than loading the rows and deleting
    # them through the session. Loading a month of history into memory to
    # throw it away would be the slowest possible way to do this.
    deleted = db.query(MonitoringResult).filter(
        MonitoringResult.checked_at < cutoff
    ).delete(synchronize_session=False)

    db.commit()

    if deleted:
        logger.info(
            "Purged %d monitoring results older than %d days.",
            deleted,
            retention_days,
        )
    return deleted
