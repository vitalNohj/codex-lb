## 1. Regression tests

- [x] 1.1 Reproduce stale pause and resume in the prepared overview for normal accounts and CLIProxyAPI sign-ins.
- [x] 1.2 Reproduce stale button state while a CLIProxyAPI pause is pending.

## 2. Implementation

- [x] 2.1 Overlay pause state from current rows without changing prepared totals, usage, or identity visibility.
- [x] 2.2 Optimistically update the overview and accounts caches, roll back targeted failures, and disable only the pending account's control across views.

## 3. Verification

- [x] 3.1 Pass focused backend and frontend tests, frontend type checking and lint, changed Python file lint and formatting, and strict validation of this OpenSpec change.
- [x] 3.2 Pause and resume in a local browser with one click each and no reload.
