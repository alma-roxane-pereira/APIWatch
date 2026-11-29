# Bug Journal

A record of defects found during development: how each one showed up, what
actually caused it, how it was fixed, and the test that prevents a regression.

## Template

### Entry template (not a bug)

- **Date:**
- **Symptom:** what was observed, including exact error text
- **How it was found:** manual testing, failing test, log inspection
- **Root cause:** the actual underlying reason, not the surface error
- **Fix:** what changed and in which file
- **Regression test:** the test added so this cannot recur

---

### BUG-001 — `git add -A` staged files from outside the project

- **Date:** 2026-11-28
- **Symptom:** `git add -A` run inside the project folder did not complete after two minutes, where it should finish instantly on fifteen small files.
- **How it was found:** the hang itself was treated as the symptom. `git rev-parse --show-toplevel` reported the repository root instead of assuming it.
- **Root cause:** a repository had been initialised two directories above the project, so the project was a subdirectory of it. `git add -A` stages the whole repository tree, so the command was staging unrelated personal documents, not the project.
- **Fix:** initialised a repository rooted at the project directory, giving the project its own history and `.gitignore`.
- **Regression test:** not unit-testable. Prevention is procedural: confirm `git rev-parse --show-toplevel` before the first commit in a new project.
- **Note:** had the push succeeded, private documents would have been published to a public repository. The cost of investigating an odd symptom was far lower than the cost of retrying the command.

### BUG-002 — timestamps lost their timezone when read back from the database

- **Date:** 2026-11-29
- **Symptom:** `POST /api/endpoints` returned `created_at` as `2026-11-29T07:51:41Z`, but `GET /api/endpoints` returned the same row's `created_at` as `2026-11-29T07:51:41` with no offset.
- **How it was found:** comparing the create and list responses during manual verification of the proxy wiring.
- **Root cause:** two causes compounding.
  1. SQLite has no native timestamp type. It stores datetimes as strings without an offset, so `DateTime(timezone=True)` does not preserve one and values are read back naive.
  2. An earlier test appeared to disprove this, because `expire_on_commit=False` meant the query was answered from the session's identity map and returned the original in-memory object. The test never read from storage, so it validated Python's value rather than the round trip.
- **Impact if unfixed:** the monitoring scheduler compares `next_check_at` against `datetime.now(timezone.utc)` on every pass. Comparing a naive datetime to an aware one raises `TypeError`, which would have broken every scheduled check.
- **Fix:** added a `UtcDateTime` column type in `app/db.py` that rejects naive values on write and attaches UTC on read, and applied it to `next_check_at` and `created_at`.
- **Regression test:** `tests/test_models.py::test_timestamps_are_utc_aware_after_a_real_database_read`, which reads the row in a second session so the value comes from the database rather than the identity map, and `test_storing_a_naive_datetime_is_rejected`.
- **Lesson:** a test that shares a session with the code under test may never reach the database. Verifying persistence requires a separate session.

### BUG-003 - concurrent checks corrupted each other through a shared test connection

- **Date:** 2026-11-29
- **Symptom:** `test_one_failing_endpoint_does_not_stop_the_others` recorded two
  results instead of three. The log showed
  `Endpoint 3 was deleted during its check; discarding result` for an endpoint
  that was never deleted.
- **How it was found:** the log line contradicted the test. Rather than
  adjusting the assertion to the observed count, the contradiction was treated
  as the evidence: `_persist_outcome` logs that message only when `db.get`
  returns `None`, so the question became why a committed row could not be
  found.
- **Root cause:** the test fixture built its engine with `StaticPool`, which
  pins a single SQLite connection so that an in-memory database stays visible
  across sessions. Once the scheduler began checking endpoints concurrently,
  three worker threads shared that one connection and interfered with each
  other's transaction state, so one thread could not see a committed row.
- **Why the application was unaffected:** in production each session takes its
  own connection from a real pool. The defect was in the test's isolation
  strategy, not in the scheduler.
- **Fix:** the scheduler tests now use a temporary file-backed SQLite database,
  which hands out real connections from a pool, matching how the application
  runs. The in-memory `StaticPool` fixture remains for the sequential request
  tests.
- **Regression test:** the same test now passes for the right reason, and the
  fixture documents why a file-backed database is required for concurrent
  access.
- **Lesson:** a test fixture that differs from production can produce failures
  that look like product bugs, and can equally hide real ones. Both happened on
  the same day: this failure was the fixture's fault, while BUG-004 was the
  product's.

### BUG-004 - the SSRF guard protected localhost only by accident

- **Date:** 2026-11-29
- **Symptom:** a test asserting that `http://localhost:8000/api/health` is
  refused began failing once DNS was stubbed across the test suite.
- **Root cause:** `localhost` was absent from the hostname blocklist. It had
  been refused only because it normally resolves to `127.0.0.1`, which the
  address check rejects. The name itself was never examined.
- **Why it mattered:** the defence depended on the resolver behaving as
  expected. A hosts-file entry or a split-horizon resolver mapping `localhost`
  elsewhere would have removed the protection, and a defence should not rest on
  configuration an attacker may influence.
- **Fix:** added `localhost`, `ip6-localhost` and `ip6-loopback` to the
  hostname blocklist, so the name is refused before resolution is attempted.
- **Regression test:**
  `tests/test_url_policy.py::TestLoopbackAndPrivateAddresses::test_loopback_is_refused`,
  parameterised over `localhost`, with a stub resolver that deliberately maps it
  to a public address.
- **Lesson:** a defence that works for a reason other than the intended one is
  not a defence. Stubbing DNS removed the coincidence and revealed the real
  behaviour.

### BUG-005 - the response-time trend double-counted failed checks

- **Date:** 2026-11-29
- **Symptom:** an endpoint with four recorded checks reported `checks=8` in its
  trend bucket, while `latency_samples` and `failures` both read 4.
- **How it was found:** not by a test. The analytics suite was green. The
  numbers were read off a live endpoint after running real checks, and the
  totals did not agree with each other: four checks cannot be eight.
- **Root cause:** `response_time_trend` tracked two counters, latency samples
  and failures, and derived the bucket's check total as their sum. A failed
  check that returned an HTTP status belongs to both: it is a failure, and its
  duration is a genuine latency measurement because a response did arrive. Such
  a check was therefore counted twice.
- **Why the tests missed it:** the existing failure test used a timeout, where
  `status_code` is `None`. In that case the two counters are disjoint and the
  sum is correct, so the test passed while the defect was present for every
  HTTP 4xx and 5xx failure, which is the common case.
- **Fix:** a separate counter increments once per row, and the bucket reports
  that instead of a derived sum.
- **Regression tests:**
  `test_a_failure_with_a_status_code_is_counted_once` reproduces the exact
  case, and `test_check_total_equals_the_number_of_rows` asserts the invariant
  across a mix of outcomes so the arithmetic cannot drift again. Both were
  confirmed to fail against the old code before the fix was applied.
- **Lesson:** a passing suite proves the cases that were written, not the
  behaviour. Two tests covered failures and both used the one failure shape
  where the bug is invisible. Reading real output found in a minute what the
  tests could not.

### BUG-006 - source file written in the wrong encoding, then made worse

- **Date:** 2026-11-29
- **Symptom:** a script could not read `EndpointList.tsx`:
  `UnicodeDecodeError: 'utf-8' codec can't decode byte 0x97 in position 460`.
- **Root cause:** an earlier patch script called `write_text` without an
  encoding, so Python used this machine's default of cp1252. The em dash and
  ellipsis in that file were stored as single cp1252 bytes, which no UTF-8
  reader can decode.
- **The second, worse bug:** the first repair decoded cp1252 and wrote the
  result with `write_text` again. In text mode Python translates every newline
  to the platform ending, so each existing `\r\n` became `\r\r\n` and the
  file gained a blank line after every line. The repair was more damaging than
  the original fault.
- **Fix:** the final repair reads and writes bytes, so nothing is translated,
  and normalises the file to LF to match `.gitattributes`. Every patch script
  now passes an explicit encoding, or operates on bytes.
- **Detection:** a sweep decodes every source file as UTF-8 and reports any
  that fail, which is how the single affected file was identified rather than
  guessed at.
- **Lesson:** two defaults caused this, both invisible at the call site:
  `write_text` uses the platform encoding, and text mode rewrites newlines.
  When repairing a file, operate on bytes, and check the result rather than
  assuming the repair worked.

### BUG-007 - deleting an endpoint left its entire history orphaned

- **Date:** 2026-11-29
- **Symptom:** after deleting every endpoint, `GET /api/logs` still returned
  check records. The live database held 63 `monitoring_results` rows, all 63 of
  them pointing at endpoints that no longer existed.
- **How it was found:** by reading the log output after a cleanup, not by a
  test. The suite was green, and it contained a test named
  `test_deleting_an_endpoint_removes_its_results` which passed throughout.
- **Root cause:** two decisions that were individually reasonable and together
  did nothing.
  1. `Endpoint.results` was declared with `passive_deletes=True`, which tells
     SQLAlchemy not to load child rows and to let the database apply the
     `ON DELETE CASCADE` clause instead.
  2. SQLite ships with foreign key enforcement **disabled**, and the setting is
     per connection rather than per database. The pragma was never enabled on
     the application's engine, so SQLite silently ignored the cascade clause.
  The deletion therefore removed the parent row and nothing else.
- **Why the test passed:** the test fixture in `conftest.py` enabled
  `PRAGMA foreign_keys=ON` on the engine it built, so the cascade worked in
  tests and only in tests. The fixture was more correct than the application.
- **Fix:** `app/db.py` now exposes `configure_sqlite`, which registers a
  connect listener setting the pragma on every connection, and the application
  engine is built through it. The 63 orphaned rows were deleted with a one-off
  query.
- **Regression tests:** `tests/test_db_integrity.py`. Two assert the pragma on
  `app.db.engine` itself, the engine the application runs on; the rest build a
  throwaway database **by calling the application's `configure_sqlite`** rather
  than registering an equivalent listener, so removing the call in `db.py`
  makes them fail. Verified separately that an engine built without it reports
  foreign keys as unenforced.
- **Lesson:** this is BUG-003's lesson a second time, in the opposite
  direction. There, a fixture that differed from production invented a failure;
  here, a fixture that differed from production hid one. A test that configures
  the thing it is testing proves only that the configuration works. The useful
  question is not "does the test pass" but "what would have to break for this
  test to fail".

### BUG-008 - patch scripts broke on line endings after the encoding fix

- **Date:** 2026-11-29
- **Symptom:** a patch script reported `could not find` for a block of text
  that was visibly present in the target file, character for character.
- **Root cause:** BUG-006's fix moved these scripts from `read_text` to
  `read_bytes().decode("utf-8")` to stop Python guessing an encoding. But
  `read_text` had also been doing universal-newline translation, turning
  `\r\n` into `\n` on the way in. Reading bytes keeps the carriage returns,
  so every search pattern written with `\n` stopped matching a file saved with
  CRLF.
- **Fix:** every project source file was normalised to LF, which
  `.gitattributes` already declared, so the committed content is unchanged.
  Patch scripts normalise newlines after decoding and write LF.
- **Lesson:** fixing one implicit behaviour exposed another that the first had
  been masking. `read_text` was doing two things silently, and only one of them
  was the problem.

### BUG-009 - an incident could report a negative outage duration

- **Date:** 2026-11-29
- **Symptom:** a route test closing an incident by hand asserted
  `duration_seconds > 0` and got `-7319.3`.
- **How it was found:** by a test, but not by a test written for it. The
  assertion was incidental to what that test was checking.
- **Root cause:** two faults with one symptom.
  1. **The test was wrong.** Its fixture pinned `NOW` to 12:00 UTC on the
     current date while the real clock was at 09:28 UTC, so the fixture's
     "30 minutes ago" was still two hours in the future. Every other test in
     the file was unaffected because they compare fixture times with each
     other. The manual-close route is the one path that stamps the *real*
     clock, so only it mixed the two.
  2. **The code was also wrong.** Nothing prevented `resolved_at` from
     preceding `started_at`. A negative outage length is not a value any
     caller can use, and the same shape is reachable in production from a
     clock that steps backwards, or from a check timestamp recorded ahead of
     the local clock.
- **Fix:** the fixture is anchored to `utcnow()`, since the code under test
  reads the real clock. Separately, `set_status` now floors the recovery time
  at the incident start, because an incident cannot recover before it began.
- **Regression test:** `test_a_recovery_cannot_precede_the_start`, which
  supplies a clock two hours behind the recorded start and asserts the
  duration is 0 rather than negative.
- **Lesson:** a frozen clock in a test is only safe when the code under test
  never reads the real one. Mixing the two produced a failure that looked like
  a product bug, was partly a test bug, and turned out to be both.

### BUG-010 - a verification script reported the opposite of the truth

- **Date:** 2026-11-29
- **Symptom:** a live check of the new incident threshold printed
  `failure 1 -> incidents: 1`, meaning an incident had opened on the very
  first failure. That contradicted both the configured threshold of three and
  254 passing tests.
- **Root cause:** again two faults.
  1. An earlier development server was still bound to port 8000. The newly
     started one could not bind, exited, and the old build, which had no
     incidents router, kept serving. `GET /api/incidents` was returning 404.
  2. The script counted results with `len(json.loads(body))` and never looked
     at the status code. A 404 body is `{"detail": "Not Found"}`, a mapping of
     length **one**, so the error was counted as one incident.
- **Fix:** the measurement helper now fails loudly on any non-200 status
  instead of measuring the error body, and the port is cleared before a
  restart rather than assumed free. Re-run, the behaviour was correct: nothing
  on the first two failures, one incident on the third.
- **Lesson:** the fault was in the instrument, not the system, and it reported
  a plausible wrong answer rather than an obvious error. `len()` over parsed
  JSON is not a count until the status code has been checked. The tests were
  right and the live reading was wrong, which is the reverse of BUG-002 and a
  reminder that neither source outranks the other.

### BUG-011 - the commonest diagnosis failure reported the least useful reason

- **Date:** 2026-11-29
- **Symptom:** with no provider credential configured, `POST
  /api/incidents/2/diagnose` returned the right status, 503, with the wrong
  explanation: `{"reason": "invalid_response", "detail": "The provider response
  could not be interpreted."}`. The expected answer was `no_credentials` with
  the name of the variable to set.
- **How it was found:** by calling the live endpoint. The unit test for this
  exact case was passing.
- **Root cause:** `build_client` assumed that constructing the provider client
  without a credential would raise, and returned `None` when it did. It does
  not. The constructor resolves credentials lazily and succeeds, and the
  failure surfaces at request time as a **plain `builtins.TypeError`** - not
  `AuthenticationError`, not `APIStatusError`, not even a subclass of the
  SDK's own base error. It therefore fell past five specific handlers into the
  broad one at the end, which exists to stop an unexpected provider failure
  taking down the request and reports `invalid_response`.
- **Why the test passed:** the test monkeypatched `build_client` to return
  `None` and then asserted that the `no_credentials` branch was taken. It
  proved the branch worked while saying nothing about whether `build_client`
  ever returns `None`. **The stub replaced exactly the code that was broken.**
- **Fix:** `build_client` now asks the constructed client which credential it
  resolved, reading `api_key`, `auth_token` and `credentials` - all three are
  `None` when there is none. Reading the client rather than the environment
  keeps the SDK's own credential precedence authoritative instead of
  reimplementing it. Separately, a `TypeError` mentioning authentication is
  caught and mapped, so a credential that disappears between the check and the
  call is still reported correctly.
- **Regression tests:** three in `tests/test_diagnosis.py`. The first deletes
  the environment variables and calls the **real** `build_client`, so the
  detection itself is under test; it fails against the old code. The second
  simulates the call-time `TypeError`. The third asserts that an unrelated
  `TypeError` is *not* mislabelled as a missing credential, so a genuine
  programming error does not send a developer hunting for a key.
- **Lesson:** a mock of the thing under test proves only that the code around
  it works. This is the third distinct version of the same mistake this week -
  BUG-003's fixture diverged from production, BUG-007's enabled a pragma
  production lacked, and here a stub stood in for the function that was wrong.
  Each time, the suite was green and the live system was not.

### BUG-012 - the frozen test clock, for the third time

- **Date:** 2026-11-29
- **Symptom:** three diagnosis tests failed because queries returned no rows
  for data the fixtures had just inserted.
- **Root cause:** the module pinned `NOW` to a literal two hours ahead of the
  real clock. Evidence windows for an unresolved incident end at the real
  "now", so every seeded check fell outside its own window.
- **Why it recurred:** BUG-009 was the same fault, and the fix was applied to
  the one file that had it rather than adopted as a convention. The next file
  written reproduced it.
- **Fix:** `REFERENCE_NOW`, anchored to `utcnow()`, now lives in
  `conftest.py` with the reasoning attached, and test modules import it. A
  frozen literal remains correct where every comparison is between the
  fixture's own timestamps; the comment states that condition so the next
  reader can tell which case they are in.
- **Lesson:** fixing an instance is not fixing a class. The first fix left no
  trace anywhere the next test file would be written, which is why the same
  bug arrived two days running.

### BUG-013 - the config loader found .env only when launched from the right directory

- **Found:** day 7, while verifying authentication against a live server.
- **Symptom:** the server refused to start, reporting that `AUTH_PASSWORD_HASH`
  and `JWT_SECRET` were unset. Both were set, in `.env`, at the project root.
- **Cause:** `SettingsConfigDict(env_file=".env")` resolves the path against the
  **current working directory**, not the package. Every earlier run had started
  uvicorn from the repository root, so the file was found; this run started it
  from `backend/`, where no `.env` exists. The configuration was therefore a
  function of the launch directory.
- **Why it is worth recording even though the symptom was loud:** the loud
  failure was the fail-fast check doing its job. Without
  `check_configuration()`, the same mistake would have started a server that
  believed authentication was enabled, rejected every login, and reported
  nothing wrong - or, if `AUTH_ENABLED=false` had been the value that went
  missing, started one that was silently open. The bug was in the path
  resolution; what turned it from an outage into a message was a decision made
  a day earlier for unrelated reasons.
- **Fix:** `PROJECT_ROOT = Path(__file__).resolve().parents[2]`, and
  `env_file=(PROJECT_ROOT / ".env", ".env")`. The project root is now a
  property of the source tree. A working-directory `.env` is still honoured and
  listed second, so it takes precedence for a deployment that wants an
  override.
- **Lesson:** a relative path in configuration is an implicit dependency on how
  the process was started, which is the one thing a config file cannot see.

### BUG-014 - the database path had the same bug, and failed silently instead

- **Found:** day 7, immediately after BUG-013, in the same verification run.
- **Symptom:** the dashboard showed no endpoints. The API returned `200` with an
  empty list, and the server log was clean.
- **Cause:** `database_url` defaulted to `sqlite:///./apiwatch.db` - also
  CWD-relative. Launching from `backend/` pointed SQLite at a path with no file,
  so SQLite **created one**, `create_all` built the schema in it, and the
  application started cleanly against an empty database. Two `apiwatch.db`
  files then existed: the real one with 2 endpoints, 23 results and 2 incidents,
  and a 45KB empty one.
- **Why this is worse than BUG-013:** identical root cause, opposite failure
  mode. The `.env` version failed closed and said so. This one failed open and
  said nothing - no error, no warning, a valid-looking empty response. Had this
  happened in a deployment rather than a test run, the conclusion available from
  the outside would have been "the monitoring data is gone".
- **Second fault found while fixing it:** `db.py` declared its own
  `DATABASE_URL = "sqlite:///./apiwatch.db"` literal and never read
  `settings.database_url` at all. The setting existed, was documented, was
  mentioned in the architecture notes as the route to PostgreSQL, and did
  nothing. Setting `DATABASE_URL` in the environment would have had no effect.
- **Fix:** the default is now absolute, derived from `PROJECT_ROOT`; `db.py`
  reads the setting; and `build_engine` applies `check_same_thread` only for
  SQLite, so the PostgreSQL path is a real path rather than a comment saying to
  remove an argument later. The empty database was deleted after confirming it
  held no rows.
- **Lesson:** the dangerous half of a pair of identical bugs is the one that
  cannot fail loudly. SQLite creating a missing file is a convenience that
  converts a configuration error into silent data loss, and nothing in the
  application layer can distinguish a new database from a lost one.

### BUG-015 - rate limiting broke fourteen tests that had nothing to do with it

- **Found:** day 7, the first full suite run after adding the limiters.
- **Symptom:** 14 failures across `test_checks_api.py` and
  `test_analytics_api.py`. Each failing test **passed when run alone**.
- **Cause:** the limiters are module-level singletons holding their counters in
  memory. Once the suite had performed 20 manual checks in aggregate, every
  later test that triggered one received a `429`. The limit was working
  correctly; the tests were sharing a resource none of them knew about.
- **Fix:** an autouse fixture in `conftest.py` resets both limiters around every
  test. Autouse rather than opt-in, because the whole problem is that a test
  author has no reason to suspect an unrelated earlier test consumed an
  allowance.
- **A second instance of the same class, caught while writing the tests for the
  limiter itself:** those tests needed a lower ceiling, and assigning
  `limiter.limit = 3` would have leaked the lower ceiling into every subsequent
  test in the session. The autouse fixture resets counters, not configuration.
  Replaced with a `tighten` fixture that goes through `monkeypatch`, so pytest
  restores it.
- **Lesson:** passes alone, fails in the suite is the signature of shared
  mutable state, and it is the most misleading failure pattern there is -
  because the obvious next step, running the failing test on its own, makes the
  evidence disappear.

### BUG-016 - a login per test made the suite four times slower

- **Found:** day 7, immediately after enabling authentication suite-wide.
- **Symptom:** runtime went from 8 seconds to 32. No test failed.
- **Cause:** the shared `client` fixture logged in to obtain a token, and it is
  function-scoped, so roughly 150 tests each performed a real bcrypt
  verification of the same password. bcrypt is deliberately slow; that is its
  purpose.
- **Fix:** a session-scoped `auth_headers` fixture performs one real login and
  every test reuses the token. Back to 8.9 seconds with authentication on every
  request.
- **Why not mock the hash instead:** because then nothing in the suite would
  ever verify a password against a real bcrypt hash, and the cost of the check
  is the check. The fixture still performs a real one, and
  `tests/test_auth.py` drives the login route directly for the cases that
  matter, including a timing assertion that would fail if the hash stopped
  running.
- **Lesson:** this is recorded as a bug rather than a tuning note because a slow
  suite is a suite people stop running. The fix also had to not quietly delete
  the coverage that caused the slowness, which is the tempting version.

### BUG-017 - stored results cannot be re-interpreted, because the config that judged them is not kept

- **Found:** after day 7, while answering the question "does this work in a real
  world scenario" by reading the live database rather than reasoning about it.
- **Symptom:** one check contradicted its neighbours. Endpoint 3 recorded 28
  checks against `https://api.github.com/this-path-does-not-exist`, all HTTP
  404. Twenty-seven are `failed`. One - result id 13, at 09:30:17 - is
  `operational`, with the same endpoint, the same status code, and
  `expected_status_codes` currently `[200]`.
- **Not a classifier bug.** `classify_result` is a pure function of its
  arguments: no clock, no network, no database. Called a thousand times with
  `status_code=404, expected_status_codes=[200]` it returns `failed` every
  time, and with `expected_status_codes=[404]` it returns `operational`. So the
  row is not wrong; it is the correct verdict under a configuration that no
  longer exists. The endpoint was briefly set to expect 404 during day 5
  verification, to exercise incident resolution without needing a real service
  to recover.
- **The actual defect:** `monitoring_results` stores
  `status_code, response_time_ms, result, error_type, error_detail, checked_at`
  and **not** the `expected_status_codes` or `latency_threshold_ms` that
  produced `result`. The verdict is kept; the rule that produced it is not.
- **Why this matters in a real deployment, which is where it would actually
  bite:** changing what an endpoint expects - a perfectly ordinary operation,
  exposed on the PATCH route - silently rewrites the meaning of all its
  history. Uptime for last month is computed from `result` values, some of
  which were decided under rules nobody can now see. The number still renders,
  which is the problem: there is no way to tell a genuine 42% month from a
  month whose threshold was edited halfway through. It also makes an incident's
  recorded cause unfalsifiable after the fact.
- **Status: open, and deliberately not fixed in a rush.** The fix is to store
  the deciding inputs on each result, which is a schema change, and this
  project uses `create_all` rather than migrations - so doing it properly means
  addressing that first. Options considered: store the two fields per row
  (simple, slightly redundant, survives any config edit); or version the
  endpoint configuration and reference the version from each result (normalised,
  and gives a change history worth having on its own, but a bigger change).
- **Lesson:** the bug was invisible from the test suite and from the UI, and
  visible in thirty seconds of looking at real accumulated data. Every test
  creates its configuration, runs its checks, and asserts - inside one
  unchanging configuration, which is the one condition under which this defect
  cannot appear. Real operation is mostly what happens between configuration
  changes.

### BUG-018 - the retention job never ran once, and said nothing about it

- **Found:** while reading `scheduler.py` aloud to write study notes. Not by a
  test, not by the UI, and not by any amount of running the application.
- **Symptom:** none. That is the entire problem. The hourly retention job
  raised `NameError: name 'purge_old_results' is not defined` on every single
  run, from the moment it was written, and the feature was reported as working
  in the README, the architecture notes and the QA report.
- **Cause, part one:** `purge_old_results` was never imported into
  `scheduler.py`. The patch script that added the job had a guard intended to
  add the import only if it was absent, and the guard misjudged its own
  condition, so the import was skipped. The module still imported cleanly,
  because a missing global is only a `NameError` when the line executes.
- **Cause, part two, which is the one worth learning from:** the job's own
  error handler was
  `except Exception: logger.exception("The retention purge failed; monitoring
  continues.")`. That handler was written for a good reason - a failed purge
  must not stop monitoring - and it converted a permanent, trivially fixable
  programming error into a log line, once an hour, in a file nobody reads. The
  feature had the appearance of working and the behaviour of not existing.
- **Why every test passed:**
  - Six tests called `purge_old_results(db, ...)` directly and proved the
    function is correct. It is.
  - `test_the_purge_job_is_registered` asserted the job id appears in the
    scheduler's job list. It does.
  - Nothing ran the job. The piece was tested and the registration was tested;
    the wiring between them was not, and that is where the bug lived.
- **Fix:** the import, plus splitting the handler. `NameError`,
  `AttributeError`, `TypeError` and `ImportError` are re-raised, because
  retrying them hourly forever cannot succeed and silence is the wrong
  response to a broken build. Everything else - a locked database, a disk
  error - is still caught and retried. Four new tests run `_purge_tick`
  itself: two of them fail with `NameError` against the old code.
- **Lesson, and it is the fourth time this project has learned it:** BUG-003,
  BUG-007 and BUG-011 were all a test exercising a component while the
  connection to that component was broken. This is the same shape, with a new
  variation - a correct, well-reasoned `except Exception` was the thing that
  hid it. The rule that follows: a broad exception handler must distinguish
  failures that retrying can fix from failures that it cannot, or it becomes a
  place where bugs go to be quiet.
- **Second lesson, about this journal:** three documents stated that retention
  worked. None of them was lying deliberately; each was written from the code
  rather than from a run. The claim "it is scheduled" was verified; the claim
  "it runs" was not, and the difference is a `NameError`.

### BUG-019 - the README described analytics the code does not implement

- **Found:** minutes after BUG-018, reading `analytics.py` to write study
  notes. Found the same way: by reading the code beside the document that
  describes it.
- **Symptom:** `README.md` advertised "p50/p95/p99 response times", and
  `docs/qa-report.md` listed "Percentile arithmetic - computed in SQL,
  asserted against hand-calculated values" as a tested area. A grep for
  `percentile|p50|p95|p99|median` across the entire backend and frontend
  returns nothing. No percentile has ever been computed, requested or tested.
- **What analytics actually computes:** count, average, minimum and maximum
  response time, over checks that produced an HTTP response; uptime with
  degraded counting as up; an error-type histogram; a bucketed trend series;
  and a degradation signal. All of that is correct and tested. None of it is a
  percentile.
- **Cause:** the claim was written when the README was, from an idea of what
  the analytics module should contain rather than from the module. Nothing
  contradicted it, because a document cannot fail a test. The QA report then
  repeated it, which is worse: that document exists specifically to say what is
  and is not verified, and it asserted coverage of code that does not exist.
- **Fix:** both documents now describe average, minimum and maximum, and state
  the absence of percentiles as a known weakness rather than a feature. The
  weakness is real: for an API performance tool, p95 is the figure that reveals
  a slow tail, and an average actively hides one. SQLite has no
  `PERCENTILE_CONT`, so adding it needs a window function or a second query -
  which is a reason it was not free, not a reason the README should have
  claimed it.
- **Lesson:** this and BUG-018 were found in the same ten minutes, by the same
  method, and they are the same failure in two different materials. BUG-018 was
  code that was scheduled but never ran; this is a document that was written but
  never checked against the thing it describes. Tests protect the code. Nothing
  protects the prose, so the prose has to be re-read against the code
  deliberately - and the most confident sentences are the ones to check first,
  because confidence is what stops anybody looking.
