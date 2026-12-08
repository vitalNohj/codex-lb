## Why

A request-log page fails to load when it includes a subscription web search. The dashboard rejects the persisted kind, and the same failure can recur when the backend adds another kind.

## What Changes

- Recognize the web search kind and show its localized label in the table and details.
- Accept unrecognized request and connection kinds as strings. Show the raw request kind in the table and details.
- Keep known kinds typed. Do not change the request-log API, storage, or routing.

## Capabilities

### Modified Capabilities

- `frontend-architecture`: keep mixed-kind request-log pages usable.
- `realtime-api-compat`: preserve typed realtime rows without requiring a closed enum.

## Impact

The dashboard Request Logs panel only. No new settings or migration.
