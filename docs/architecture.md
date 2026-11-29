# Architecture

## Overview

```text
            React + TypeScript dashboard
                        |
                        | HTTP, /api proxied in development
                        v
                  FastAPI application
                        |
        +---------------+---------------+
        |                               |
        v                               v
   REST routers                  APScheduler job
   (endpoints, checks,           (every 15 seconds)
    history)                           |
        |                               v
        |                        monitoring engine
        |                         perform_check
        |                               |
        |                               v
        |                             HTTPX
        |                               |
        |                               v
        |                      registered endpoints
        |                               |
        +---------------+---------------+
                        |
                        v
                   SQLAlchemy
                        |
                        v
            SQLite (PostgreSQL planned)
```

## Layers and why they are separate

| Module | Responsibility | Deliberately does not |
|---|---|---|
| `health.py` | Decide what a check means | Touch the network, database or clock |
| `monitoring.py` | Send one request; record one outcome | Decide when checks happen |
| `scheduler.py` | Decide when checks happen | Know how a check is performed |
| `routers/` | Translate HTTP to and from the above | Contain business logic |
| `schemas.py` | Define what crosses the HTTP boundary | Define what is stored |
| `models.py` | Define what is stored | Define what is returned |

The split between `models.py` and `schemas.py` is the one that carries a
security consequence. An endpoint's request headers may contain API keys and
bearer tokens. They are stored, because a check cannot be made without them,
but `EndpointRead` has no `headers` field, so no response can contain them
even by accident. A boolean `has_headers` reports that credentials are
configured without disclosing them.

The split between `monitoring.py` and `health.py` exists because the
classification rule is the part most likely to change. Keeping it a pure
function of its inputs means it can be exercised exhaustively without a
server, a database or a clock.

## Concurrency model

Health checks are I/O-bound: nearly all of a check's duration is spent waiting
for a remote server. They therefore run as concurrent coroutines on the
application's event loop rather than on threads, with a semaphore bounding how
many are in flight so that a large number of due endpoints cannot exhaust
connections.

Database access is synchronous SQLAlchemy, which would block the event loop, so
every database interaction inside a monitoring pass is handed to a worker
thread with `asyncio.to_thread`. Each endpoint uses its own short-lived session
inside that thread. A session is not safe to share between threads, and a short
session avoids holding a connection open while a slow HTTP request is in
flight.

The endpoint is loaded again before its outcome is written, rather than reusing
the instance the check started with, because its configuration may have been
edited or the endpoint deleted while the request was in flight.

## Scheduling and its resolution

The scheduler polls every `scheduler_tick_seconds` (15 by default) for active
endpoints whose `next_check_at` has passed.

This means **the effective interval is the configured interval rounded up to
the next tick**. An endpoint on a 30 second interval whose check completes at
`:05.8` becomes due at `:35.8`, which the tick at `:35.5` just misses, so it is
checked at `:50`. Observed in practice: a 30 second interval produced a 45
second gap.

Two consequences follow:

- The tick must stay well below the shortest interval the API accepts. The
  minimum interval is 30 seconds and the tick is 15.
- Intervals are a floor, not a guarantee. A monitor that must check at exact
  times needs a per-endpoint scheduled job rather than a polling pass.

`next_check_at` advances from the current time rather than from its previous
value. Advancing from the previous value would make a monitor that fell behind,
after a restart or a long outage, fire a burst of catch-up checks for every
interval it missed.

The job is registered with `max_instances=1`, so a pass slower than the tick
cannot overlap the next one and check an endpoint twice concurrently, and with
`coalesce=True`, so missed passes collapse into one rather than queueing.

Because the manual check endpoint advances `next_check_at` exactly as the
scheduler does, repeatedly triggering it cannot cause a monitored service to be
called more often than its configured interval allows.

## Failure handling

A failing endpoint is the normal observation this system exists to make, so
`perform_check` does not raise for one. Timeouts, refused connections and
server errors are returned as data.

Failures are categorised rather than collapsed into one status, because each
calls for different investigation:

| Category | Points at |
|---|---|
| `timeout` | Latency or an unresponsive service |
| `dns_failure` | A wrong hostname or a DNS problem |
| `ssl_error` | An expired or invalid certificate |
| `connection_error` | A refused connection or a down host |
| `http_client_error` | The monitor's own request, such as bad credentials |
| `http_server_error` | A fault inside the monitored service |
| `unexpected_status` | A response outside the configured expectations |

`perform_check` also catches unanticipated exceptions deliberately broadly. It
runs for every endpoint on every pass, so an exception escaping it would stop
checks for every other endpoint.

## Protecting the monitor from what it monitors

- **Response bodies are read to a 64 KiB cap and discarded.** The body is never
  needed, and without a cap one endpoint returning a very large response would
  consume the monitor's memory. It is read rather than skipped so that the
  measured duration covers the full transfer.
- **Redirects are not followed.** A redirect names a destination other than the
  one whose safety was validated, which is the core of the server-side request
  forgery risk. An endpoint that legitimately redirects can list 301 or 302
  among its expected status codes.
- **Certificate verification stays on.** A monitor that ignored certificate
  errors could not detect an expired certificate, which is one of the failures
  it most needs to catch.
- **URLs are stripped of credentials and query parameters** before appearing in
  any stored message or log line. Secrets reach logs through URLs more often
  than through headers.
- **Request headers and response bodies are never stored.** Headers may carry
  credentials; bodies may carry user data that should not be retained.

## Incidents

A failed check is an event; an incident is the thing a person acts on. Without
grouping, an outage produces one alert per interval for as long as it lasts,
which is how alerting gets muted.

Three rules define the lifecycle, and each is a judgment call rather than a
fact. They live in `app/incidents.py` with the reasoning beside them.

| Rule | Choice | Why |
|---|---|---|
| Opening | three consecutive failures | one failed check is frequently a blip: a dropped packet, a restart, a brief rate limit. Waiting for a run trades a little detection latency for a large drop in noise. |
| Start time | the **first** failure in the run | the outage began when the endpoint began failing. Stamping the threshold crossing instead would understate every outage by roughly the threshold times the interval. |
| Resolution | one successful check | requiring a run of successes would hold incidents open after the service was demonstrably answering again. A flapping service is better described as several short incidents than as one long one spanning the working periods. |
| Degraded | counts as a success | consistent with the uptime figure. The endpoint answered correctly, and an incident describes one that is not answering. |

### Where the evaluation lives

Incident state is advanced inside `monitoring.record_check`, not in its
callers. A scheduled check and a manually triggered one must behave
identically, and the single function that persists a result is the only place
that guarantees no path can forget. The URL policy is structured the same way
for the same reason.

The result row, the endpoint new status and any incident change commit in one
transaction. Separate commits would permit a recorded failure with no
incident, or an incident referencing a check that was never stored.

`record_check` flushes before evaluating, because the pending result would
otherwise be invisible to the query that counts the failure run, leaving the
run one check short on every evaluation.

### Two unresolved states

`open` and `investigating` are both unresolved. Queries for "currently
failing" therefore filter on `resolved_at IS NULL` rather than on `status`,
which has one meaning instead of two. The API exposes `unresolved_only` as a
flag distinct from the status filter so that callers need not know this, and
`is_resolved` is sent to the frontend for the same reason.

`duration_seconds` is measured to the recovery, not to the present moment, so
an ongoing incident has none; a value that grew on each request would depend
on when it was read. The recovery time is floored at the incident start, since
an incident cannot recover before it began.

## Known gaps

These are understood and outstanding, not overlooked.

- **DNS rebinding is narrowed, not closed.** `url_policy.py` resolves a
  hostname and checks every address it returns, and the check is repeated
  immediately before each request rather than only at registration. The HTTP
  client then resolves the name again when it connects, so a record that
  changes between validation and connection remains a gap. Closing it requires
  connecting to the validated address rather than to the name, which means a
  custom transport.
- **No authentication.** Every endpoint is readable and writable by anyone who
  can reach the API. Ownership checks have a single seam prepared for them in
  `_get_or_404`.
- **No rate limiting on the manual check endpoint,** which causes the server to
  send a request to a user-supplied address on demand.
- **`create_all` instead of migrations.** It creates missing tables but never
  alters existing ones, so a schema change requires deleting the development
  database. Alembic replaces it before there is data worth keeping.
- **Single process only.** Duplicate-check prevention relies on
  `max_instances=1` within one process. Running two instances would require
  claiming rows in the database instead.
- **No retention policy.** Monitoring results accumulate without bound.
