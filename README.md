# APIWatch

An API monitoring, performance analysis and incident diagnosis platform.

Register API endpoints, run automated health checks on a schedule, track uptime
and response times, detect incidents, and generate structured diagnostic reports.

**Monitor. Detect. Diagnose.**

## Status

In development.

## Stack

| Layer | Technology |
|---|---|
| Frontend | React, TypeScript, Vite |
| Backend | Python, FastAPI |
| ORM | SQLAlchemy |
| Database | SQLite (PostgreSQL planned) |
| Scheduler | APScheduler |
| HTTP client | HTTPX |
| Testing | Pytest |

## Project layout

```
backend/
  app/
    main.py       FastAPI application and router wiring
    config.py     Settings loaded from the environment
    db.py         Engine, session factory, declarative base
    models.py     SQLAlchemy table definitions
    schemas.py    Pydantic request and response models
    routers/      HTTP route handlers
  tests/          Pytest suite
frontend/         React dashboard
```

## Setup

```bash
python -m venv .venv
.venv/Scripts/activate
pip install -r backend/requirements.txt
uvicorn app.main:app --reload --app-dir backend
```

## Documentation

- [Architecture](docs/architecture.md)
- [Bug journal](docs/bug-journal.md)
- [Code review log](docs/code-review-log.md)
- [QA report](docs/qa-report.md)
