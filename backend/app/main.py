"""FastAPI application entry point."""

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .config import settings
from .db import Base, engine
from .routers import endpoints


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Create database tables on startup.

    Adequate while the schema is still changing. A migration tool such as
    Alembic replaces this before the schema needs to change without data loss.
    """
    Base.metadata.create_all(bind=engine)
    yield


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


@app.get("/api/health", tags=["system"])
def health():
    """Liveness check for the monitoring platform itself."""
    return {"status": "ok", "service": settings.app_name}
