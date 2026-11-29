# QA report

What is tested, how, and where the coverage is thin. Written to be useful to
somebody deciding whether to trust this code, which means the gaps matter more
than the totals.

**Status:** 438 tests, all passing, about 20 seconds.

---

## 1. Strategy

### The rule this project kept running into

> **A test that configures or stubs the thing it tests proves only that the
> surrounding code works.**

This was learned three separate times before it stuck, and it is the single
most load-bearing idea in this document:

| Bug | What the test did | What it therefore proved |
|---|---|---|
| BUG-003 | The fixture built its own engine with its own settings | That the fixture worked |
| BUG-007 | The fixture set `PRAGMA foreign_keys=ON`; the app never did | That SQLite can enforce foreign keys |
| BUG-011 | Monkeypatched `build_client` — the exact function that was broken | That the mock returned what the mock returned |

All three passed while the application was broken. BUG-007 is the worst of
them: a test named for cascade deletion passed for days while 63 orphaned rows
accumulated in the real database.

The practice that came out of it: **tests reach for the application's own
objects**, not reconstructions of them. `test_db_integrity.py` asserts the
pragma on `app.db.engine` itself and builds throwaway databases through the
application's own `configure_sqlite`, so deleting that function from `db.py`
breaks the tests. That is the property a regression test needs and the one all
three failures lacked.

### Mutation testing, where it was worth the time

For anything security- or money-related, a passing test is not evidence on its
own — it has to fail when the code is wrong. Each of these was verified by
breaking the code deliberately and confirming the suite noticed:

| Mutation applied | Tests broken |
|---|---|
| Remove `dependencies=[Depends(require_user)]` from one router | 10 |
| Accept any token regardless of signature | 15 |
| Return early on a wrong username (the timing leak) | 1 |
| Remove the `PRAGMA foreign_keys=ON` listener | 5 |
| Include `endpoint.headers` in the diagnosis evidence | 5 |
| Include `endpoint.request_body` in the evidence | 4 |
| Skip `sanitize_url` on the evidence URL | 4 |
| Raise the evidence detail truncation limit | 4 |
| Shift the incident start to the last failure instead of the first | 6 |
| Open an incident at 1 failure instead of the threshold | 5 |
| Alert on every failed check, not only the transition | 2 |
| Narrow the catch-all so a delivery error escapes into the scheduler | 1 |
| Send a rebuilt payload instead of the frozen one | 1 |
| Deliver notifications regardless of their status | 1 |
| Skip `sanitize_url` in the alert payload | 1 |

Every row above was re-run against the final code before publishing it, which corrected three counts carried over from earlier in the week. A QA report with stale numbers is the same class of problem as BUG-010: an instrument that argues everything is fine.

The timing-leak mutation is the one worth singling out. Short-circuiting
`authenticate` on a wrong username is a change no reviewer would flag as a bug
— it looks like an obvious optimisation — and it turns the login route into a
way to confirm whether an account name is correct. Exactly one test catches it,
and it catches it by measurement rather than by inspection.

### What is deliberately not mocked

| Not mocked | Why |
|---|---|
| bcrypt | Hashing a password that is never verified against a real hash proves nothing. The suite pays the real cost once per session. |
| Token issue and verification | Every test in the suite carries a token from a real login. |
| SQLAlchemy and SQLite | An in-memory database is a real database. Mocking the ORM would test the mock's idea of SQL. |
| Foreign key enforcement | The entire point of BUG-007. |
| Latency arithmetic | Average, minimum and maximum computed in SQL, asserted against hand-calculated values. There are no percentiles; see BUG-019. |

### What is mocked, and the risk that leaves

| Mocked | Via | Residual risk |
|---|---|---|
| Outbound HTTP | `httpx.MockTransport` | Real-network behaviour — TLS failures, redirects, slow reads — is not exercised. Partly covered by live runs against real endpoints. |
| The language model | A fake `diagnose` | **The quality of real diagnoses is entirely unmeasured.** See gaps. |
| Wall-clock time | `REFERENCE_NOW` in conftest | Frozen-clock drift caused BUG-009 and BUG-012. Now one shared anchor rather than per-file constants. |

---

## 2. Coverage by area

| Area | Tests | Confidence | Why |
|---|---|---|---|
| URL policy / SSRF | 72 | **High** | The largest suite, for the most dangerous feature. Covers IPv4, IPv6, IPv6-mapped IPv4, decimal and octal encodings, DNS rebinding, redirects, and the credential-in-URL case. |
| Authentication | 59 | **High** | Mutation-tested three ways. Every protected route asserted individually, and the route list reconciled against the app's own route table. |
| Analytics | 60 | **High for what exists** | Averages, bounds, uptime, trend bucketing and the degradation signal, asserted against hand-calculated values; empty and single-row windows covered. No percentiles exist to test. |
| Diagnosis | 54 | **High for the boundary, none for quality** | The privacy allowlist is mutation-tested four ways. What the model actually says is untested. |
| Incidents | 45 | **High** | All three judgment calls (threshold, start time, resolution) mutation-tested. |
| Monitoring / checks | 36 | **Medium-high** | Every failure classification covered. Real network conditions are not. |
| Endpoints CRUD | 16 | **High** | Validation bounds, not-found, cascade delete. |
| Rate limiting | 14 | **Medium-high** | Includes a 100-thread concurrency test proving the lock holds. Window expiry is tested with a zero-length window rather than by waiting. |
| Retention | 13 | **Medium-high** | The function is thoroughly tested. The *job* was not, and never ran once - see BUG-018. Four tests now run `_purge_tick` itself. |
| Alerting | 40 | **High** | Mutation-tested five ways, including that a delivery error cannot escape into the scheduler. Verified live against a real receiver, including killing it mid-outage. |
| Scheduler | 8 | **Medium** | Job registration and overlap prevention. Long-running drift is not tested. |
| Config completeness | 4 | **High** | Asserts `.env.example` documents every setting the code reads, and no secret is committed to it. |
| Database integrity | 5 | **High** | The BUG-007 regression tests. |
| **Frontend** | **0** | **Low** | Type-checked and verified against live payloads by hand. Nothing automated. |

---

## 3. Verified against a running system

Mocked tests can agree with each other and all be wrong together. These were
checked against a live server with a real database:

| Verified | Result |
|---|---|
| Incident thresholds | 0, 0, 1, 1 incidents after 1, 2, 3, 4 consecutive failures |
| Full incident lifecycle | open → investigating → resolved across an 18-second real outage |
| Cascade delete | Deleting an endpoint left 0 orphaned rows (previously 63) |
| Anonymous access to all 15 protected routes | 401 on every one |
| Wrong username vs wrong password | Byte-identical responses, including status |
| Forged token signature | 401 |
| Rate limit on manual checks | Exactly 20 × `201`, then `429` with `Retry-After: 30` |
| Diagnosis without a credential | `503`, reason `no_credentials`, `is_retryable: false`, server stayed healthy |
| TypeScript interfaces vs live payloads | Exact field match |
| API enums vs TypeScript unions | Exact match, via shared `Literal` aliases |
| Alert delivered end to end | Real HTTP POST to a local receiver; payload inspected as a receiver sees it |
| No re-alerting | Six consecutive failures produced exactly one `incident_opened` |
| Recovery alert | `incident_resolved` with a 47-second duration, described in seconds not "1 minutes" |
| **A dead webhook cannot break monitoring** | Receiver killed mid-outage: checks kept returning 201, API stayed healthy, zero tracebacks |
| Retry and recovery | Backoff observed at 2s then 10s; the queued alert delivered when the receiver returned |
| Backlog visibility | `/api/health` reported `undelivered: 1` while the webhook was down, `0` after |
| Cascade reaches notifications | Deleting the endpoint left 0 orphaned notification rows |
| Zero tracebacks in the server log | Confirmed after every run above |

### Not verified

- **A real diagnosis call.** No API key in this environment. The request shape,
  the parsing, and all nine failure paths are tested; one successful round trip
  against the real provider is not.
- **The UI rendered in a browser.** Nothing was clicked. What *was* verified is
  the whole network path the browser takes: with the Vite dev server and the
  API both running, a login posted to `/api/auth/token` through the dev proxy
  returned `200` and a token whose fields match what `api.ts` destructures, the
  same proxy served `200` on four authenticated data routes and `401` without a
  token, and a wrong password returned `401`. So the proxy configuration, the
  route paths, the form encoding and the token contract are all confirmed. What
  remains unverified is whether the components draw the right thing with that
  data - which is exactly the gap REVIEW-007 fell through.
- **The PostgreSQL branch.** `build_engine` has a non-SQLite path; no driver is
  installed, so it is unexercised.

---

## 4. Defect statistics

19 bugs recorded ([bug journal](bug-journal.md)), 17 review findings
([review log](code-review-log.md)).

### Where the bugs came from

| Root cause | Count | Bugs |
|---|---|---|
| A test that exercised a component while its wiring was broken | 4 | 003, 007, 011, 018 |
| A broad exception handler that hid a permanent error | 1 | 018 |
| A path resolved against the working directory | 2 | 013, 014 |
| Shared mutable state between tests | 2 | 015, 016 |
| Frozen or drifting clock in fixtures | 2 | 009, 012 |
| A fix applied to one file instead of becoming a convention | 2 | 008, 012 |
| Instrumentation that reported the opposite of the truth | 1 | 010 |
| Platform default assumed rather than checked | 1 | 007 |
| Environment or tooling | 3 | 001, 002, 006 |

Counts exceed 16 because two bugs had two causes each.

### What this says

**Nine of eighteen bugs were in the tests or the tooling, not the application.**
That is not a sign the application was clean — it is a sign that a broken
instrument is the most expensive kind of defect, because it actively argues
that nothing is wrong. BUG-010 is the clearest case: a verification script
reported a feature working when it was not, because `len()` of a 404 error body
counted as one result.

**Two bugs recurred because a fix was not generalised.** BUG-009 fixed a frozen
clock in one test file; BUG-012 was the same bug in a different file three days
later. The fix that finally held was moving the anchor into `conftest.py` with
the reasoning attached, so the next person does not have to rediscover why.

**Eight of 17 review findings were problems I introduced myself**, including
one — a function written purely to justify an unused import — that no reviewer
would have had reason to question. Self-review caught these; the tests did not,
because each was invisible to them. REVIEW-007 is the sharpest: a CSS custom
property that did not exist, which both `tsc` and `vite build` accepted
silently, because an invalid CSS value is simply ignored at computed-value
time.

---

## 5. Gaps, ranked by what they would cost

**1. Diagnosis quality is unmeasured.** Everything around the model call is
tested. Whether its answers are correct, useful, or dangerous nonsense is
unknown. Closing this needs a labelled set of real incidents with known causes
and a scoring rubric — a day of work on its own, and the honest reason it is
not done.

**2. No automated frontend tests.** 2,400 lines of TypeScript with zero test
coverage. Type-checking catches shape errors; it does not catch a component
that renders the wrong thing. REVIEW-007 is the proof: a styling bug that
passed both the compiler and the build.

**3. Alerting goes to exactly one destination, with no grouping or
escalation.** It sends a message when the state changes, which is the part
whose absence made the rest incomplete. A real on-call setup needs more.

**4. No spend cap on diagnosis.** The rate limit bounds calls per hour; nothing
bounds cost per month. A forgotten loop over many incidents is affordable but
not free.

**5. Single-process assumptions in two places.** The rate limiter's counters and
the scheduler's overlap prevention both assume one process. Documented in both
modules, but a second worker would silently double the effective rate limit and
run every check twice.

**6. No test for long-running scheduler behaviour.** Jobs are tested for
registration and overlap. Clock drift, a missed window, or a job that hangs
past its interval are not.

**7. Retention has never run on a large table.** It is tested for correctness on
a handful of rows. Whether deleting a month of rows from SQLite blocks long
enough to matter is unmeasured.

---

## 6. How to run it

```bash
cd backend
pytest                           # the whole suite, ~14s
pytest tests/test_auth.py -v     # one area
pytest -k "incident"             # by name
```

To reproduce the mutation results in section 1, break the code deliberately and
confirm the stated number of tests fail. A mutation that breaks nothing is a
test gap, and worth adding a test for rather than shrugging at.
