## Why

A catalog refresh can remove the last advertiser of a model on a paused owner's plan. Continuity selection then reports a model policy conflict, even when the client sent the complete conversation and another eligible account could answer.

## What changes

- Distinguish an unavailable owner missing from the active catalog from an owner denied by current routing policy.
- Use the existing fresh, account-neutral bridge path for a verified unanchored full resend before any upstream submission. Keep bound turns and explicit policy denials closed.

## Impact

Native HTTP Responses bridge and required-owner selection. No setting, schema, provider order or key grant changes.
