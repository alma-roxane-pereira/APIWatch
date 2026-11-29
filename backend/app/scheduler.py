"""Background scheduling of health checks.

The scheduler decides *when* checks run. It deliberately contains no knowledge
of how a check is performed or what its result means; that lives in
monitoring.py and health.py.

Concurrency model
-----------------
Checks are I/O-bound: almost all of a check's duration is spent waiting for a
remote server. They are therefore run concurrently on the event loop rather
than on threads, with a semaphore bounding how many are in flight so that a
hundred due endpoints cannot open a hundred simultaneous connections.

Database work is synchronous SQLAlchemy, which would block the event loop, so
each database interaction is handed to a worker thread. Every endpoint gets its
own short-lived session inside that thread rather than sharing one across the
pass: a session is not safe to use from several threads, and a short session
holds no connection open while a slow HTTP request is in flight.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select

from . import alerting
from .config import settings
from .db import SessionLocal
from .models import Endpoint, utcnow
from .monitoring import (
    CheckOutcome,
    build_client,
    perform_check,
    purge_old_results,
    record_check,
    sanitize_url,
)

logger = logging.getLogger(__name__)

JOB_ID = "monitor_due_endpoints"
ALERT_JOB_ID = "deliver_alerts"
PURGE_JOB_ID = "purge_old_results"


def _due_endpoint_ids(now: datetime) -> list[int]:
    """Return the ids of active endpoints whose next check time has passed.

    Only ids are returned, not ORM objects: each check loads its own endpoint
    in its own session, so nothing is shared between threads.
    """
    with SessionLocal() as db:
        stmt = (
            select(Endpoint.id)
            .where(Endpoint.is_active.is_(True))
            .where(Endpoint.next_check_at <= now)
            .order_by(Endpoint.next_check_at)
        )
        return list(db.scalars(stmt).all())


def _load_endpoint(endpoint_id: int) -> Endpoint | None:
    """Load one endpoint for checking.

    The returned instance is detached from its session. perform_check reads
    only already-loaded scalar columns, so no lazy load can be triggered after
    the session closes.
    """
    with SessionLocal() as db:
        return db.get(Endpoint, endpoint_id)


def _persist_outcome(endpoint_id: int, outcome: CheckOutcome) -> None:
    """Record an outcome against a freshly loaded endpoint.

    The endpoint is loaded again rather than reusing the instance passed to
    perform_check, because its configuration may have been edited while the
    HTTP request was in flight.
    """
    with SessionLocal() as db:
        endpoint = db.get(Endpoint, endpoint_id)
        if endpoint is None:
            # Deleted mid-check. There is nothing to attach the result to, and
            # a result for a deleted endpoint has no meaning.
            logger.info(
                "Endpoint %s was deleted during its check; discarding result",
                endpoint_id,
            )
            return
        record_check(db, endpoint, outcome)


async def check_one_endpoint(
    client: httpx.AsyncClient,
    endpoint_id: int,
    semaphore: asyncio.Semaphore,
) -> str | None:
    """Check a single endpoint and record the outcome.

    Returns the resulting health status, or None if the check could not be
    attempted. Exceptions are never propagated: this coroutine is gathered
    alongside every other due endpoint, and one failure must not affect the
    others.
    """
    async with semaphore:
        try:
            endpoint = await asyncio.to_thread(_load_endpoint, endpoint_id)
            if endpoint is None or not endpoint.is_active:
                return None

            outcome = await perform_check(client, endpoint)
            await asyncio.to_thread(_persist_outcome, endpoint_id, outcome)

            logger.info(
                "Checked endpoint %s (%s): %s in %.0f ms",
                endpoint_id,
                sanitize_url(endpoint.url),
                outcome.result,
                outcome.response_time_ms,
            )
            return outcome.result

        except Exception:
            # perform_check handles its own errors, so reaching here means
            # something failed in the database work or the scheduling itself.
            # It is logged and swallowed so the pass continues.
            logger.exception("Failed to complete check for endpoint %s", endpoint_id)
            return None


async def run_due_checks(now: datetime | None = None) -> int:
    """Run every check that is currently due. Returns how many ran.

    One HTTP client is created per pass and shared by every check in it, so
    connections are pooled and TLS handshakes are reused across endpoints on
    the same host.
    """
    now = now or utcnow()

    endpoint_ids = await asyncio.to_thread(_due_endpoint_ids, now)
    if not endpoint_ids:
        return 0

    logger.debug("Monitoring pass: %d endpoint(s) due", len(endpoint_ids))

    semaphore = asyncio.Semaphore(settings.max_concurrent_checks)

    async with build_client() as client:
        await asyncio.gather(
            *(
                check_one_endpoint(client, endpoint_id, semaphore)
                for endpoint_id in endpoint_ids
            )
        )

    return len(endpoint_ids)


async def _tick() -> None:
    """The scheduled job. Wraps run_due_checks so nothing escapes to APScheduler."""
    try:
        await run_due_checks()
    except Exception:
        logger.exception("Monitoring pass failed")


async def _purge_tick() -> None:
    """Apply the retention policy.

    Runs on its own schedule rather than inside the monitoring pass, so a slow
    delete over a large table cannot delay a health check. The database work
    goes to a thread for the same reason the checks' does: the session is
    synchronous and would otherwise block the event loop the checks run on.
    """
    try:
        await asyncio.to_thread(_purge_in_session)
    except (NameError, AttributeError, TypeError, ImportError):
        # A programming error, not a transient failure. Re-raised because
        # retrying it hourly forever would never succeed, and swallowing it is
        # how this job ran for a day doing nothing at all: a missing import
        # was caught here and logged once an hour where nobody read it.
        #
        # APScheduler logs the raise and keeps the job scheduled, so the
        # scheduler survives either way; the difference is that the failure is
        # now loud.
        logger.exception(
            "The retention purge is broken in a way retrying cannot fix."
        )
        raise
    except Exception:
        # Everything else - a locked database, a disk error - is transient.
        # Monitoring is the job; retention is housekeeping, and the next run
        # will retry.
        logger.exception("The retention purge failed; monitoring continues.")


def _purge_in_session() -> int:
    """Open a short-lived session and purge within it."""
    db = SessionLocal()
    try:
        return purge_old_results(db)
    finally:
        db.close()


async def _alert_tick() -> None:
    """Deliver queued alerts.

    A separate job from the monitoring pass on purpose. If delivery ran inside
    that pass, an unreachable webhook would add its timeout to every tick and
    slow the checks down - alerting degrading monitoring is the one thing
    app/alerting.py exists to prevent.

    The HTTP client is created per pass rather than shared with the monitoring
    client, so a webhook holding a connection open cannot consume the pool the
    checks need.
    """
    if not settings.alerts_enabled:
        return

    try:
        async with httpx.AsyncClient(follow_redirects=False) as client:
            delivered, failed = await _deliver(client)

        if delivered or failed:
            logger.info(
                "Alert delivery pass: %d delivered, %d still pending.",
                delivered,
                failed,
            )
    except Exception:
        # Never propagate: a raising job would be removed by APScheduler and
        # alerting would stop silently for the life of the process.
        logger.exception("The alert delivery pass failed; monitoring continues.")


async def _deliver(client: httpx.AsyncClient) -> tuple[int, int]:
    """Run one delivery pass against a short-lived session.

    The session is synchronous, so it is opened and closed here rather than
    held across awaits; the HTTP work inside deliver_pending is what actually
    needs the event loop.
    """
    db = SessionLocal()
    try:
        return await alerting.deliver_pending(db, client)
    finally:
        db.close()


def create_scheduler() -> AsyncIOScheduler:
    """Build the scheduler without starting it."""
    scheduler = AsyncIOScheduler(timezone="UTC")

    scheduler.add_job(
        _tick,
        trigger="interval",
        seconds=settings.scheduler_tick_seconds,
        id=JOB_ID,
        # One pass at a time. Without this, a pass slower than the tick
        # interval would overlap the next one and the same endpoint could be
        # checked twice concurrently.
        max_instances=1,
        # If passes were missed, run one, not one per missed interval.
        coalesce=True,
        # Tolerance for a pass that starts late under load.
        misfire_grace_time=settings.scheduler_tick_seconds,
    )

    if settings.alerts_enabled:
        scheduler.add_job(
            _alert_tick,
            trigger="interval",
            seconds=settings.alert_tick_seconds,
            id=ALERT_JOB_ID,
            max_instances=1,
            coalesce=True,
        )

    if settings.retention_days > 0:
        scheduler.add_job(
            _purge_tick,
            trigger="interval",
            # Hourly rather than on every tick: the cutoff moves by seconds,
            # so purging more often would scan the table repeatedly to delete
            # almost nothing.
            hours=1,
            id=PURGE_JOB_ID,
            max_instances=1,
            coalesce=True,
        )

    return scheduler
