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
