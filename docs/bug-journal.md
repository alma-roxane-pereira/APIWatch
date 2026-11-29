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
