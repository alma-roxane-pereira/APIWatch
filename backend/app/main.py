"""FastAPI application entry point."""

import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session

from . import alerting
from .config import settings
from .db import Base, engine, get_db
from .routers import analytics, auth, endpoints, incidents
from .security import check_configuration
from .scheduler import create_scheduler

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Prepare the database and run the monitoring scheduler.

    create_all is adequate while the schema is still changing. A migration
    tool such as Alembic replaces it before the schema needs to change without
    losing data.

    The scheduler is started here rather than as a separate process so that
    development needs one command. It shares the API's event loop, which is
    why checks are concurrent coroutines and database work is handed to
    threads.
    """
    # Before anything else: an instance that cannot authenticate must
    # not come up and start serving requests.
    check_configuration()
    alerting.check_configuration()

    Base.metadata.create_all(bind=engine)

    scheduler = None
    if settings.scheduler_enabled:
        scheduler = create_scheduler()
        scheduler.start()
        logging.getLogger(__name__).info(
            "Monitoring scheduler started (tick every %ss)",
            settings.scheduler_tick_seconds,
        )

    try:
        yield
    finally:
        if scheduler is not None:
            # wait=False so shutdown is not blocked by a check already in
            # flight; its result is simply not recorded.
            scheduler.shutdown(wait=False)


app = FastAPI(
    title=settings.app_name,
    description="API monitoring, performance analysis and incident diagnosis.",
    version="0.1.0",
    lifespan=lifespan,
)

# The dashboard is served from a different origin in development, so the
# browser requires explicit permission. Origins are listed rather than
# wildcarded because credentialed requests are rejected under a wildcard.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(endpoints.router)
app.include_router(auth.router)
app.include_router(analytics.router)
app.include_router(incidents.router)


@app.get("/api/health", tags=["system"])
def health(db: Session = Depends(get_db)):
    """Liveness check for the monitoring platform itself.

    Reports the alert backlog, because the one failure this tool must not have
    is a silent one. A webhook that stopped working would otherwise look
    exactly like a quiet week: no alerts arriving, nothing wrong on the
    dashboard. A backlog that only grows is the signal that something is
    wrong with the alerting itself.

    Deliberately says nothing about which endpoints are watched or how they
    are doing. This route is unauthenticated so that uptime checks can call
    it, and it reports only facts an unauthenticated caller could already
    determine by connecting.
    """
    body = {"status": "ok", "service": settings.app_name}

    if settings.alerts_enabled:
        body["alerts"] = {
            "enabled": True,
            "undelivered": alerting.undelivered_count(db),
        }
    else:
        body["alerts"] = {"enabled": False}

    return body
