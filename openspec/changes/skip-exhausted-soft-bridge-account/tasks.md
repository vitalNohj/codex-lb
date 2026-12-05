## 1. Implementation

- [x] Expose confirmed long 5-hour exhaustion to warm bridge admission using the existing usage invalidation path.
- [x] Route only unsent account-neutral soft-affinity turns through scoped selection; preserve existing response owners and retry boundaries.

## 2. Verification

- [x] Reproduce the failing warm route on the base, with raw, manual pause, healthy and new-affinity controls.
- [x] Add coverage for time and freshness boundaries, scope and model filters, owner retention, payload preservation, and automatic refill.
- [x] Verify mixed-window refill hints and that an exhausted lane used by a prior continuation remains available for that owner after an independent turn forks.
- [x] Verify that pool exhaustion uses the first proven refill across accounts with both windows blocked and omits hints from accounts with unknown weekly evidence.
