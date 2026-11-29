# Code Review Log

A record of code that was reviewed and rejected or revised before being
accepted into the project, with the reasoning behind each decision.

## Template

### Entry template (not a finding)

- **Date:**
- **File / feature:**
- **Problem found:** correctness, security, performance, or maintainability
- **Why it mattered:** the concrete failure it would have caused
- **Resolution:** what was changed instead

---

### REVIEW-001 — state setters shadowed the global timer functions

- **Date:** 2026-11-29
- **File:** `frontend/src/components/EndpointForm.tsx`
- **Problem found:** `useState` destructuring named the setters `setTimeout` and `setInterval`, shadowing the browser globals of the same names inside the component.
- **Why it mattered:** the code works today, but any later use of a real `setTimeout` in this component — a debounce on the URL field, for instance — would silently call the state setter instead, producing a bug with no error message.
- **Resolution:** renamed to `timeoutSeconds` / `setTimeoutSeconds` and `intervalSeconds` / `setIntervalSeconds`, which also matches the API field names.

### REVIEW-002 — constructor parameter property rejected by the compiler

- **Date:** 2026-11-29
- **File:** `frontend/src/api.ts`
- **Problem found:** `ApiError` declared its status field as a constructor parameter property (`constructor(message: string, public status: number)`). The build failed with `TS1294: This syntax is not allowed when 'erasableSyntaxOnly' is enabled`.
- **Why it mattered:** parameter properties emit runtime assignments from a type annotation, so the syntax is not type-erasable. The current Vite TypeScript template enables `erasableSyntaxOnly`, which forbids it.
- **Resolution:** declared `readonly status: number` as a class field and assigned it in the constructor body.

### REVIEW-003 - redundant index on the fastest-growing table

- **Date:** 2026-11-29
- **File:** `backend/app/models.py`
- **Problem found:** `MonitoringResult.endpoint_id` was declared with
  `index=True` while `__table_args__` also defined a composite index on
  `(endpoint_id, checked_at)`, producing three indexes where two were needed.
- **Why it mattered:** a B-tree index serves prefix lookups, so the composite
  index already answers every query filtering on `endpoint_id` alone. The extra
  index added write cost to the table that grows fastest, for no read benefit.
- **Resolution:** removed `index=True` from the column and documented why the
  composite index suffices.

### REVIEW-004 - localhost was blocked only by way of DNS

- **Date:** 2026-11-29
- **File:** `backend/app/url_policy.py`
- **Problem found:** the hostname blocklist covered `.internal`, `.local` and
  cloud metadata names but not `localhost` itself.
- **Why it mattered:** see BUG-004. The guard worked by coincidence rather than
  by design.
- **Resolution:** added the loopback hostnames to the blocklist.
- **Note:** the test was right and the implementation was wrong. A stub that
  behaves differently from production is what made the gap visible.

### REVIEW-005 - Starlette status constant renamed

- **Date:** 2026-11-29
- **File:** `backend/app/routers/endpoints.py`
- **Problem found:** `status.HTTP_422_UNPROCESSABLE_ENTITY` emitted a
  deprecation warning; the installed Starlette renamed it to
  `HTTP_422_UNPROCESSABLE_CONTENT`.
- **Resolution:** used the numeric literal `422`. The number is fixed by the
  HTTP specification, whereas the constant's name has now changed once and may
  change again.

### REVIEW-006 - status colours were indistinguishable to colourblind readers

- **Date:** 2026-11-29
- **File:** `frontend/src/index.css`
- **Problem found:** the green `#3fb950` used for *operational* and the amber
  `#d29922` used for *degraded* were measured at a colour difference of 5.1
  under simulated protanopia, against a target of 8 and a hard floor of 6. A
  red-green colourblind reader could not tell the two states apart by colour.
- **How it was found:** the palette was run through a validator rather than
  judged by eye. The two colours look obviously different to normal vision,
  which is exactly why the problem would not have been noticed.
- **Why it mattered:** the status badge is the primary signal in the interface.
  Each badge does also carry its status as text, which keeps the dashboard
  usable rather than broken, but colour was intended to be readable at a
  glance and for a portion of readers it was not.
- **Resolution:** under protanopia both greens and ambers collapse toward
  yellow, so hue cannot separate them; the fix is lightness. The green was
  darkened to `#2ea043` and the amber lightened to `#f0c850`, raising the
  measured difference to 17.1. The reasoning is recorded in a comment at the
  top of the stylesheet so a future change does not undo it.
- **Note:** the validator also flags the lightened amber as outside the
  lightness band for categorical series fills. That check governs chart series
  colours; these are badge text and borders on a dark surface, where the
  brighter value helps contrast. The deviation is deliberate and noted rather
  than silently ignored.

### REVIEW-007 - a CSS custom property that was never defined

- **Generated code:** the incident stylesheet referred to `var(--text-muted)`
  in five places.
- **The problem:** the project token is named `--muted`. `--text-muted` does
  not exist anywhere in the project.
- **Why it mattered:** an undefined custom property raises no error and fails
  no build. The declaration becomes invalid at computed-value time and the
  property inherits instead, so all five elements would have rendered in the
  inherited text colour. `tsc` passed, `vite build` passed, and the page would
  simply have looked slightly wrong in a way nobody would attribute to a typo.
- **How it was caught:** by listing the tokens the new rules depended on and
  comparing that list against the tokens actually defined on `:root`, rather
  than by loading the page.
- **Change:** renamed to `--muted`, and a check now extracts every `var()`
  reference in the file and asserts it resolves to a defined token.
- **Lesson:** CSS fails silently by design. A stylesheet needs its own check
  that names have not drifted, because no stage of the build will object.

### REVIEW-008 - the incident count that counted an error message

- **Generated code:** a shell helper measuring incidents with
  `len(json.loads(body))`.
- **The problem:** it ignored the HTTP status. On a 404 the body is a
  single-key object, so `len()` returned 1, which read as "one incident".
- **Why it mattered:** it produced a confident, plausible, wrong result that
  appeared to contradict both the implementation and the test suite, and sent
  several minutes into suspecting correct code.
- **Change:** the helper exits with an error on any non-200 response.
- **Lesson:** verification code deserves the same scepticism as the code it
  verifies. It is usually shorter, written faster and reviewed less, which
  makes it likelier to be wrong, and when it is wrong it undermines trust in
  the thing that was actually correct.

### REVIEW-009 - the response schema did not publish its own closed set

- **Generated code:** `DiagnosisRead.category` and `.confidence` were typed as
  `str`, while the model's output schema constrained both to `Literal` sets.
- **The problem:** the stored values were always valid, because everything
  written to the column came through the validated output schema. But the
  published API contract said `string`, so the frontend's nine-value union was
  backed by nothing, and `CATEGORY_LABELS[category]` was an unchecked lookup
  against a set the API never promised.
- **How it was caught:** by extracting the enum from the generated OpenAPI
  document and comparing it with the TypeScript union. The field names matched
  exactly; the enum comparison returned False.
- **Change:** the two closed sets are named once in `diagnosis.py` and
  imported by `schemas.py`, so the model's output contract and the API's
  response contract are the same declaration. The OpenAPI document now
  publishes both enums and they match the frontend union exactly.
- **Lesson:** "the data is always valid in practice" and "the contract says so"
  are different properties. Only the second survives someone else writing a
  client.

### REVIEW-010 - a function invented to justify an unused import

- **Generated code:** `diagnosis.py` imported `timedelta` and `HealthStatus`
  without using either, and then defined `_unused_timedelta_guard()` whose
  docstring said it existed "so the timedelta import is justified by use".
- **The problem:** that is backwards. The import was unnecessary, and adding
  dead code to make it look necessary turns a trivial cleanup into a function
  a future reader has to understand and decide about.
- **Change:** both imports deleted along with the function.
- **Lesson:** worth recording because the fault is in the reasoning rather
  than the syntax. The code satisfied a self-imposed rule - no unused imports -
  by adding something worse than what the rule forbade.

### REVIEW-011 - the protected-route list could silently fall behind the application

- **Context:** authentication is attached to routers via
  `dependencies=[Depends(require_user)]` rather than per route, so a new route
  on an existing router is protected automatically.
- **Finding:** the test asserting that protected routes reject anonymous callers
  worked from a hand-written list of 15 routes. That list proves those 15 are
  protected. It proves nothing about route 16, and nothing at all about a new
  **router** registered in `main.py` without the dependency - which is the
  failure that actually matters, because it would leave a whole area of the API
  open while every existing test kept passing.
- **Change:** added a test that reads `app.openapi()["paths"]`, subtracts the
  documented protected routes and a small explicit `open_by_design` set
  (`/api/health`, `/api/auth/token`), and fails if anything remains. Adding a
  route now forces a deliberate decision about which set it belongs to.
- **Caught by this immediately:** the first version compared concrete request
  URLs (`/api/endpoints/1`) against OpenAPI templates
  (`/api/endpoints/{endpoint_id}`) and reported all ten parameterised routes as
  unaccounted for. Each entry now carries both forms, since the test needs the
  URL to make a request and the template to reconcile.
- **Lesson:** a hand-maintained inventory in a test is only as good as the
  discipline of whoever edits it next. Reconciling it against the framework's
  own route table converts that discipline into a failing test.

### REVIEW-012 - a comment promising a future fix, where a conditional belonged

- **Context:** `db.py` passed `connect_args={"check_same_thread": False}`
  unconditionally, with a comment reading "This argument is specific to SQLite
  and must be removed when moving to PostgreSQL."
- **Finding:** the comment is an instruction to a person who may not read it, to
  perform a step whose omission produces a `TypeError` at engine construction.
  Everything needed to make the decision - the URL scheme - is available at the
  point of the call. A comment was standing in for a two-line branch.
- **Change:** `build_engine(url)` applies SQLite options for SQLite URLs and
  `pool_pre_ping=True` otherwise. The SQLite-specific reasoning stayed in the
  docstring, now describing why the branch exists rather than what somebody
  should do later.
- **Honest limitation:** the PostgreSQL branch is unexercised - no driver is
  installed - and that is recorded in the README and the QA report rather than
  implied to work.
- **Lesson:** a comment that says "remember to change this" is a reminder with
  no delivery mechanism. If the condition is computable, the code should
  compute it.

### REVIEW-013 - published QA figures had drifted from the code

- **Context:** the QA report tabulates ten deliberate mutations and how many
  tests each breaks, as evidence that the tests are not vacuous.
- **Finding:** before publishing, every row was re-run against the final code.
  Three counts were wrong: two had been transposed between the
  `endpoint.headers` and `sanitize_url` mutations, and the incident-threshold
  mutation was recorded as breaking 7 tests when it breaks 5. The numbers had
  been correct when first measured, days and several refactors earlier.
- **Change:** all three corrected, and a line added to the report stating that
  the table was re-verified, so a reader knows the figures are current rather
  than historical.
- **Why this matters more than its size:** the entire purpose of that table is
  to be evidence. A table of unverified numbers claiming the tests are rigorous
  is the same failure as BUG-010 - an instrument arguing that everything is
  fine. Of all the content in this project, mutation counts are the easiest to
  state without checking and the least likely to be challenged.
- **Lesson:** a document that makes quantitative claims about the code needs
  re-running, not re-reading, before it ships.

### REVIEW-014 - a regex matched a single-line decorator the code did not have

- **Context:** a script applying the rate limiter to the manual-check route
  located it with a regex expecting `@router.post("/{endpoint_id}/check"` on one
  line.
- **Finding:** the decorator spans four lines, so the pattern did not match. The
  script stopped with "check route not found" and changed nothing.
- **Change:** replaced the regex with exact multi-line string matching, as used
  everywhere else in this project's patch scripts.
- **Why it is logged as a finding rather than a passing annoyance:** the same
  class of error on day 7 earlier - "insert after the last line starting with
  `from ..`" - matched the opening line of a multi-line import and produced a
  `SyntaxError` in two routers. That one failed loudly. A regex that silently
  matches the *wrong* region is the version that edits working code, and the
  only thing separating these two outcomes was which way the pattern happened
  to be wrong.
- **Lesson:** patch scripts should assert on exact text and fail when it is
  absent. Pattern matching over source structure trades a small amount of
  typing for a failure mode that is hard to notice.

### REVIEW-015 - a dead conditional left in the alert delivery job

- **Context:** writing the scheduler job for alert delivery, while deciding
  whether the database work needed `asyncio.to_thread`.
- **Finding:** I left the decision in the source as
  `await asyncio.to_thread(_deliver_in_session_sync, client) if False else
  await _deliver(client)` - an expression with a constant condition, one dead
  branch, and a call to a function that does not exist. It would have run
  correctly forever, because `if False` always takes the live branch.
- **Why it would have survived review and testing:** the tests pass, the
  behaviour is right, and the dead branch cannot execute. Nothing would ever
  fail. A reader would have had to work out what `_deliver_in_session_sync`
  was, discover it does not exist, and then establish that it never runs.
- **Change:** reduced to `delivered, failed = await _deliver(client)`.
- **Lesson:** this is the second instance of the same fault - REVIEW-010 was a
  function written purely to justify an unused import. Both are thinking left
  in the file after the thinking finished. The pattern to watch for is a
  construct whose only purpose is to record a decision I had already made;
  the decision belongs in the commit message or a comment, not in an
  expression the interpreter has to evaluate.

### REVIEW-016 - the settings-completeness test earned its place immediately

- **Context:** `tests/test_config_documented.py` was added on day 7 to assert
  that `.env.example` documents every setting the code reads.
- **Finding:** the first full suite run after adding the five alerting
  settings failed on that test, naming all five. It was the only failure.
- **Why this is worth logging as a review finding rather than a passing
  success:** the test was written because twelve settings had already drifted
  undocumented, and the honest question about such a test is whether it will
  ever fire again or just sit there. It fired on the very next feature, before
  the feature was committed, which is the whole value - the alternative is
  somebody discovering months later that `ALERT_MAX_ATTEMPTS` exists.
- **Change:** none to the test. The five settings were documented, with the
  reasoning for the SSRF asymmetry included, because a reader who notices that
  one URL skips the guard deserves to find out why in the same file.
- **Lesson:** a test that asserts a document matches the code pays for itself
  the first time somebody adds a feature in a hurry. It is also the cheapest
  kind of test to write, which makes the ratio hard to beat.

### REVIEW-017 - a broad exception handler that hid a build error for a day

- **Context:** `_purge_tick` in `scheduler.py` wrapped its work in
  `except Exception` and logged. The reasoning was sound and is still in the
  code: a failed retention purge must never stop monitoring.
- **Finding:** the handler could not tell a transient failure from a permanent
  one, so it treated `NameError` - a missing import, fixable in one line and
  never recoverable by retrying - exactly like a momentarily locked database.
  See BUG-018: the job did nothing for a day and reported it only to a log
  file, hourly.
- **Change:** `NameError`, `AttributeError`, `TypeError` and `ImportError` are
  logged and re-raised; everything else is caught as before. APScheduler logs
  the raise and keeps the job scheduled, so the scheduler still survives - the
  difference is only that the failure is now loud.
- **The general rule this produced:** every `except Exception` in this project
  now has to answer one question - *can retrying this ever work?* If not, it
  does not belong in the same branch as the failures where retrying is the
  whole point. The two other broad handlers were checked against this:
  `perform_check` is correct, because every error it catches is a real
  observation about a remote service and its own `INTERNAL_ERROR` branch calls
  `logger.exception`; `alerting.deliver_one` is correct, because it records the
  failure on a row with a bounded attempt count, so a permanent error exhausts
  its attempts and ends up visible as a `failed` notification rather than
  retried forever.
- **Lesson:** "never let this break the main job" and "never hide a broken
  build" are both correct, and a single `except Exception` can only serve one
  of them.
