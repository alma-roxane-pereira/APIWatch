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

## AI incident diagnosis

An incident records *that* an endpoint failed. Diagnosis asks a language model
*why*, and returns a structured answer rather than prose so the result can be
stored, filtered, and tested like any other record.

Three constraints shape the design, in priority order.

### The model never receives a credential

`diagnosis.build_evidence` is an **allowlist**, and it is the only place that
decision is made. It names every field it emits, so adding a column to
`Endpoint` cannot silently widen what leaves the system. It never reads
`endpoint.headers` or `endpoint.request_body`, which is where the credentials
for the monitored API live, and the URL goes through the monitoring layer's
`sanitize_url`, which strips userinfo and replaces the query string with a
marker. Response bodies are not a concern because this system never stores
them.

This is enforced by tests rather than by intention. The test fixture plants a
recognisable token in all four places a credential realistically appears - a
header, the request body, the URL userinfo, and the URL query - and the tests
search the payload, the rendered prompt, and every argument of the outbound
call for it. One test pins the exact set of endpoint fields sent, so it fails
whenever the payload gains a field; that failure is a prompt to make a
decision, not a bug to silence. Four mutations - leaking the headers, leaking
the body, sending the raw URL, and removing the sanitiser - each break between
four and five of these tests.

### It degrades honestly

No credential, no network, a rate limit, a timeout, a refusal, and an
unparseable answer are all ordinary outcomes. Each returns a
`DiagnosisUnavailable` carrying a machine-readable `reason`, a sentence naming
what to change, and `is_retryable` so the UI can distinguish "try again" from
"go and configure something". The route reports it as a 503 and stores
nothing.

It does not fabricate a diagnosis and does not return a success containing
nothing. A monitoring tool that answered "no problem found" because it could
not reach its analysis provider would be actively misleading.

### The answer is a reading, not a verdict

The output schema requires a confidence level and a `needs_more_data` flag,
and the prompt instructs the model to use them rather than guess. An incident
with two timeouts does not contain enough information to identify a root
cause, and saying so is the correct answer. The UI shows the confidence beside
the conclusion, keeps the reasoning visible so the conclusion can be checked
against it, and labels the panel as a model's suggestion.

### Cost and caching

Each diagnosis is a billed request, which makes reuse a correctness property
rather than an optimisation.

- `GET /api/incidents/{id}/diagnosis` returns what is stored and never calls
  the provider, so opening a page costs nothing. A GET that spent money would
  be a trap for any client that prefetches or retries.
- `POST /api/incidents/{id}/diagnose` reuses an existing answer unless the
  incident has changed since it was produced, and `?force=true` overrides that.
- Staleness is defined by evidence, not by time: more failures, or a recovery
  that happened after the diagnosis. An unchanged incident produces identical
  evidence an hour later, so re-running would buy a differently worded version
  of the same answer.
- The model that answered is recorded as the provider reports it, not as
  requested, so a server-side fallback to a different model is visible in the
  record instead of being misattributed.

### Prompt construction

Evidence is rendered as readable lines and a table of checks rather than dumped
as JSON: the same facts, but easier for a model to reason over and far easier
for a person to read when working out why a diagnosis was wrong. Check times
are offsets from the incident start rather than wall-clock timestamps, which
shows ordering and spacing directly and keeps the prompt byte-identical across
runs. A short baseline of checks from *before* the incident is included,
because latency rising beforehand is what distinguishes a saturated service
from one flatly rejecting requests, and without it that signal is invisible.


## Alerting

Incidents used to be recorded and never announced, which made APIWatch a
dashboard somebody had to remember to check.

### Transitions, not states

Alerts fire on exactly two events: an incident opening and an incident
resolving. Never on "still open". A tool that reports an ongoing outage every
minute trains its readers to filter it, and a filtered alert is worse than no
alert because it still reads as coverage. The enqueue call therefore sits on
the branch of `open_or_update` that *creates* an incident, not the branch that
updates one - verified by a test that drives ten consecutive failures and
asserts exactly one alert.

The recovery alert matters as much as the outage alert: an unclosed alert
leaves people assuming something is still broken.

### A queue, not a POST

The obvious implementation posts the webhook where the incident is created. It
fails in three ways, each of them specifically during an outage:

1. A slow or hanging receiver would delay the transaction that records a
   check, so one unreachable chat service would degrade the monitoring it was
   meant to report on.
2. A failed POST would be lost, leaving an incident that nobody was told
   about and no record anywhere that a notification was owed. The dashboard
   would look correct.
3. A crash between committing the incident and sending would leave no trace.

Instead, `enqueue` writes a `notifications` row inside the caller's
transaction, and a separate scheduler job delivers due rows. The alert cannot
be lost, delivery is off the monitoring path, failures retry with backoff
(2s, 10s, 60s, 5m), and an exhausted notification is kept rather than deleted
so that "what did we miss?" has an answer.

The payload is frozen at enqueue time, not rebuilt at delivery. An "opened"
alert that sat in a queue while the incident recovered must not deliver a
message claiming the service is still down.

### Permanent failures are not retried

A 4xx other than 408 or 429 means the receiver rejected the request itself, so
attempts are exhausted immediately with an error naming the status. Spending
four retries to confirm a misconfigured URL delays the real diagnosis and
hides it behind "pending".

### The SSRF asymmetry, stated deliberately

`url_policy.py` refuses private and link-local destinations for monitored
endpoints, because those URLs arrive from the API and are untrusted. The
webhook URL arrives from the environment, set by whoever runs the process, and
an internal relay on a private address is a legitimate target. So the guard is
**not** applied to it.

This is a decision, not an omission, and there is a test pinning it so a later
change cannot quietly "fix" it into uselessness. What is enforced instead: the
URL must parse, must be http or https, and is validated at startup rather than
at delivery - a typo should be a message on a calm day, not silence during an
outage.

### Visible failure

`GET /api/health` reports the undelivered count. A webhook that stopped working
would otherwise look exactly like a quiet week, and that is the one failure
mode this feature cannot be allowed to have. The count is a number, not a
list, because the route is unauthenticated.

### Not built

No grouping, no escalation, no on-call schedules, no suppression windows, no
digest mode, no delivery to more than one destination. Each is a real feature
of a real alerting system; what exists here is the thing whose absence made
everything else incomplete.

## Known gaps

- Diagnosis quality is unmeasured. There is no eval set, so there is no
  evidence about how often the model is right. Everything mechanical about the
  feature is tested; the judgment it produces is not, and the UI is worded to
  reflect that.
- No spend cap. `POST /{id}/diagnose` is now limited to 20 calls an hour and
  reuses an unchanged answer, so repeated presses cost nothing and a loop is
  bounded. Neither of those bounds **money**: nothing tracks cumulative spend
  or stops at a monthly figure. The per-call token counts are recorded on each
  diagnosis, so the data to build that exists.
These are understood and outstanding, not overlooked.

- **DNS rebinding is narrowed, not closed.** `url_policy.py` resolves a
  hostname and checks every address it returns, and the check is repeated
  immediately before each request rather than only at registration. The HTTP
  client then resolves the name again when it connects, so a record that
  changes between validation and connection remains a gap. Closing it requires
  connecting to the validated address rather than to the name, which means a
  custom transport.
- **One account, no audit trail.** Authentication was added on day 7: a single
  operator account, bcrypt-hashed password, signed tokens, and the dependency
  attached to whole routers so a new route cannot miss it. What it does not
  give is any record of *who* did something, because there is only ever one
  answer. Multi-user would need ownership checks, for which `_get_or_404` is
  the prepared seam.
- **`create_all` instead of migrations.** It creates missing tables but never
  alters existing ones, so a schema change requires deleting the development
  database. Alembic replaces it before there is data worth keeping.
- **Single process only.** Duplicate-check prevention relies on
  `max_instances=1` within one process. Running two instances would require
  claiming rows in the database instead.
- **No retention policy.** Monitoring results accumulate without bound.

### Added on day 7

- **Two single-process assumptions.** The rate limiter holds its counters in
  memory and the scheduler prevents overlap within one process. A second worker
  would double the effective rate limit and run every check twice. Both modules
  state this; neither detects it.
- **The PostgreSQL path is written but unexercised.** `build_engine` branches on
  the URL scheme and applies the right options for each, but no driver is
  installed here, so only the SQLite branch has ever run.
- **Retention has only been tested on small tables.** Correctness is covered.
  Whether deleting a month of rows from SQLite blocks long enough to delay a
  health check is unmeasured; the job runs hourly and in a worker thread to
  limit the damage if it does.
- **No automated frontend tests.** 2,400 lines of TypeScript, type-checked and
  verified by hand against live payloads, with no test that asserts a component
  renders the right thing. REVIEW-007 - a CSS variable that did not exist,
  accepted silently by both `tsc` and `vite build` - is what this gap looks
  like in practice.

- **A result does not record the configuration that judged it.** `result` is
  stored; the `expected_status_codes` and `latency_threshold_ms` that produced
  it are not. Editing what an endpoint expects therefore changes the meaning of
  its existing history, and nothing in the stored data reveals that it
  happened. Found in live data as a single HTTP 404 recorded `operational`
  among 27 identical ones recorded `failed`. See BUG-017; the fix is a schema
  change and this project has no migrations yet.
- **Nothing notifies anyone.** There is no email, webhook, Slack or paging
  integration. Incidents open, change state and resolve entirely inside the
  database, so the dashboard has to be looked at for any of it to be noticed.
  For a tool whose purpose is to tell you when something broke, this is the
  largest functional gap in the project, and it is a gap in scope rather than
  in quality: it was never built, as opposed to built badly.
- **No deployment story.** No Dockerfile, no compose file, no CI, no service
  unit. It runs from a terminal with `uvicorn --reload`, and monitoring stops
  when that terminal closes.
