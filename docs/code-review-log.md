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
