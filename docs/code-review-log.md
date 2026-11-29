# Code Review Log

A record of code that was reviewed and rejected or revised before being
accepted into the project, with the reasoning behind each decision.

## Template

### REVIEW-000 — short title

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
