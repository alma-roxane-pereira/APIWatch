# Bug Journal

A record of defects found during development: how each one showed up, what
actually caused it, how it was fixed, and the test that prevents a regression.

## Template

### BUG-000 — short title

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
