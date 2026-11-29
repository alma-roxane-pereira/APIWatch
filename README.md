# APIWatch

Monitors HTTP endpoints, groups their failures into incidents, and explains
those incidents in plain language.
The working software is the point,
but so are two documents that usually never get written down:
[a bug journal](docs/bug-journal.md) recording every defect found during the
build and what caused it, and [a code review log](docs/code-review-log.md)
recording what review caught and what it missed.

---

## What it does

**Monitoring.** Register an endpoint with an interval and a timeout. A
background scheduler checks it, records the status code and response time, and
classifies the outcome as operational, degraded or failed. Timeouts, DNS
failures and connection refusals are recorded as results rather than raised as
errors, because an endpoint being down is the thing being measured, not an
exception.

**Analytics.** Uptime percentage, average/minimum/maximum response time, error
breakdown by type, a bucketed response-time trend and a degradation signal.
Computed in SQL over a requested window rather than in Python over everything.

Only checks that produced an HTTP response count toward latency: a timeout
contributes its full timeout duration and a refused connection almost nothing,
so averaging either in would describe the failure rather than the service.
Degraded checks count as *up* for uptime, because the endpoint answered.

**Incidents.** Three consecutive failures open an incident. Further failures
extend it; a success resolves it. An incident has a lifecycle (open,
investigating, resolved), a duration, and a dominant error type. It carries its
own summary so it stays meaningful after the underlying checks have aged out.

**Diagnosis.** An incident can be sent to a language model, which returns a
probable cause, a category, a confidence level, its reasoning, and recommended
actions. The payload it receives is built from an allowlist: URLs are
sanitised, query strings redacted, error details truncated, and timestamps sent
as offsets rather than wall-clock times. Request headers and bodies are never
included, because those are where credentials live.

**Alerting.** An incident opening or resolving posts a webhook — Slack,
Discord, Teams or your own receiver, since the payload carries a `text` field
beside its structured fields. Alerts fire on those two transitions only, never
on "still down", because an alert that repeats is an alert people mute.

Each alert is written to the database in the same transaction as the incident
and delivered by a background job with bounded retries. So a webhook that is
down does not lose alerts, a webhook that is misconfigured leaves a record of
exactly what nobody was told, and a webhook that hangs cannot slow the checks.
The health endpoint reports the undelivered count, because the one failure a
monitoring tool must not have is a silent one.

**Hardening.** A single operator account with a bcrypt-hashed password and
signed tokens. An SSRF guard that refuses private and link-local destinations.
Rate limits on the two routes that cost something to call. A retention policy
so check history does not grow without bound - which did nothing at all for a
day, because of a missing import its own error handler swallowed (BUG-018).

---

## Running it

Requires Python 3.12+ and Node 20+.

```bash
# Backend
cd backend
python -m venv ../.venv
../.venv/Scripts/activate          # Windows; use source ../.venv/bin/activate elsewhere
pip install -r requirements.txt

# Configure. Copy the template and generate credentials:
cp ../.env.example ../.env
python -m app.hash_password        # prints the four auth lines to paste into .env

uvicorn app.main:app --reload
```

```bash
# Frontend, in a second terminal
cd frontend
npm install
npm run dev
```

The API is at `http://localhost:8000`, its interactive docs at
`http://localhost:8000/docs`, and the dashboard at `http://localhost:5173`.

APIWatch **refuses to start** with authentication enabled and no password hash
or signing secret, and tells you which command generates the missing one. That
is deliberate: the alternatives are generating a secret at import time, which
silently invalidates every token on restart, or falling back to a default,
which means anyone who has read this source can mint a valid token. To run
without authentication on a machine only you can reach, set
`AUTH_ENABLED=false` — it logs a warning every start.

---

## Testing

```bash
cd backend && pytest
```

438 tests, about 20 seconds. They run against an in-memory SQLite database and
a mock HTTP transport, so no network access and no real waiting.

Every test runs through real authentication: the shared client holds a token
issued by a real login against a real bcrypt hash. One login is reused for the
whole session, because logging in per test took the suite from 8 seconds to 32
to re-verify the same password 150 times.

Where the tests are weak, [the QA report](docs/qa-report.md) says so rather
than implying coverage is uniform.

---

## Layout

```
backend/
  app/
    main.py          Application setup, lifespan, router registration
    config.py        Every setting, with its reasoning
    db.py            Engine, session factory, SQLite foreign-key enforcement
    models.py        Endpoint, MonitoringResult, Incident, Diagnosis
    schemas.py       Request and response contracts
    monitoring.py    Performing a check, recording it, retention
    scheduler.py     The background loop
    incidents.py     Incident lifecycle
    diagnosis.py     Evidence building and the provider call
    analytics.py     Uptime, latency, trends, degradation signal
    url_policy.py    The SSRF guard
    security.py      Password hashing, tokens, the auth dependency
    rate_limit.py    Limits on the two expensive routes
    alerting.py      Queueing and delivering incident alerts
    routers/         HTTP layer only
  tests/             438 tests
frontend/src/
  App.tsx            Composition and data loading
  api.ts             The only module that knows the backend exists
  components/        Dashboard, incident list and detail, diagnosis, login
docs/
  architecture.md    How it fits together, and what is missing
  bug-journal.md     19 defects, each with its root cause
  code-review-log.md 17 review findings, including the ones I caused
  qa-report.md       Test strategy, what is verified, what is not
```

---

## Decisions worth explaining

**SQLite, not PostgreSQL.** One writer, a known deployment, and no setup step
for whoever clones this. `DATABASE_URL` points at PostgreSQL when that stops
being true, and the engine applies only the options its backend accepts.

**Foreign keys are enforced explicitly.** SQLite ships with them off, and the
setting is per connection, not per database. Deleting an endpoint left its
entire history behind as orphaned rows — 63 of them — while a test named for
exactly that behaviour passed, because the test fixture set the pragma and the
application never did. This is BUG-007 in the
[bug journal](docs/bug-journal.md), and it is the single most useful thing I
learned this week.

**The incident threshold is 3.** One failure opens an incident for every
transient blip; five means a four-minute outage at a one-minute interval goes
unrecorded. Three is a judgment call, it is configurable, and
[the architecture notes](docs/architecture.md) say so rather than presenting it
as derived.

**Diagnosis degrades honestly.** Nine distinct unavailability reasons — no
credential, rate limited, timed out, invalid response, and so on — each
returned as a value with a retryable flag, not raised as an exception. A
monitoring tool that breaks when its optional AI feature breaks is worse than
one without the feature.

**Authentication is attached to routers, not routes.** A per-route decorator is
one line away from being forgotten on the next route someone adds, and a
forgotten authentication check looks exactly like a working one until somebody
goes looking. A test reconciles the list of protected routes against the
application's own route table, so a new router registered without the
dependency fails the suite.

**The rate limiter is in-process, and says so.** Counters live in memory, so
behind several workers each would enforce its own allowance. For a
single-process deployment that is sufficient; the module docstring states the
limitation, because a limiter that looks authoritative and is not is worse than
an obviously simple one.

---

## Known gaps

Listed here rather than discovered later. The fuller list is in
[architecture.md](docs/architecture.md).

- **Nothing notifies anyone.** No email, webhook or paging. Incidents open and
  resolve inside the database, so the dashboard has to be watched for any of it
  to be noticed. For a tool whose job is to tell you when something broke, this
  is the biggest functional gap here — and it is a gap in scope, not in
  quality: it was never built, rather than built badly.
- **A result does not record the configuration that judged it.** Editing what
  an endpoint expects silently changes the meaning of its existing history, and
  nothing in the stored data shows that it happened. Found in live data, not by
  a test — see BUG-017.
- **No deployment story.** No container, no CI, no service unit. Monitoring
  stops when the terminal closes.
- **Diagnosis quality is unmeasured.** The plumbing is tested thoroughly; the
  usefulness of the answers is not, and would need a labelled set of real
  incidents.
- **No percentiles.** Latency is reported as average, minimum and maximum. For
  an API monitoring tool that is a genuine weakness — a p95 is what reveals a
  slow tail that an average hides, and SQLite has no `PERCENTILE_CONT`, so it
  needs a window function or a second query. The README claimed p50/p95/p99 for
  several days before anyone read the code beside it (BUG-019).
- **No spend cap.** The rate limit bounds calls per hour, not dollars per month.
- **Alerting has no grouping, escalation, on-call schedule or suppression
  window.** It sends a message when the state changes. Each of those is a real
  feature of a real alerting system and each is a project of its own.
- **One account.** Deliberate, but it means no audit trail of who did what.
- **The rate limiter and the scheduler both assume one process.**
- **The PostgreSQL path is written but unexercised** — no driver is installed in
  the development environment, so only the SQLite branch is verified.
- **No browser-level UI tests.** The frontend is type-checked, and its network
  path is verified end to end through the dev proxy — login, token contract,
  authenticated and anonymous responses. What is not verified is whether the
  components render the right thing, and nothing clicks through it.
