## Why

Pause and Resume writes succeed, but the dashboard repeats a prepared overview until the next background refresh. The old button label makes another click send the same operation instead of its inverse.

## What Changes

- Show the current pause state on the prepared dashboard overview without refreshing its usage data.
- Change the selected account's Pause or Resume control optimistically in the dashboard and accounts list. Restore it and show an error if the write fails.
- Prevent duplicate requests for the same account without blocking changes to other accounts.

## Capabilities

### Modified Capabilities

- `query-caching`: Overlay current pause state when serving a prepared overview.
- `frontend-architecture`: Make Pause and Resume controls immediate and independent for each account.

## Impact

No API shape, database schema, preparation interval, or routing behavior changes. The controls use the existing pause and resume API paths.
