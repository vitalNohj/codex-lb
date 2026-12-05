## Why

A required native HTTP bridge owner can fail with `continuity_owner_policy_conflict` even when it satisfies the request's current selection policy. The selector can use a snapshot invalidated while it was loading, or discard the owner candidates when no account is administratively selectable. Neither result means the client lost its grant or chose an incompatible model.

## What Changes

- Recheck a required-owner policy rejection once if the local selection snapshot was invalidated during the read.
- Keep continuity ownership candidates independent of account availability, even for an empty routing pool.
- Correlate persistent policy rejections with the outer request ID and an allowlisted exclusion reason. Do not log owner, key, or payload data in this event.
- Do not expand the account-neutral replay contract or change the public error for a genuine policy exclusion.

## Impact

- Affected specs: `sticky-session-operations`.
- Affected code: required-owner account selection and native Responses regression tests.
- No settings, migrations, provider-order changes, or client changes.
