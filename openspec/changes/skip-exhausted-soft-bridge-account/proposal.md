## Why

The HTTP Responses bridge can reuse a warm native Codex account after its fresh 5-hour usage sample reaches 100%. The raw route already selects a healthy peer in this case. A prompt cache preference alone should not keep a new turn on a confirmed exhausted account for hours.

## What Changes

- Before sending an independent, unpinned turn on a soft prompt-cache lane, check for a fresh standard 5-hour exhaustion with more than 60 minutes to refill.
- Use the scoped native selector for a separate bridge lane. Keep existing owner aliases and do not move continuations.
- Report pool quota only when the eligible pool is quota exhausted. Leave hard pins, additional-model quota policy, and upstream retry and replay behavior unchanged.

## Capabilities

### Modified Capabilities

- `account-routing`: admit self-contained, unpinned Responses turns to a healthy eligible bridge account instead of following exhausted soft affinity.

## Impact

HTTP Responses bridge admission, usage invalidation and native account selection. No new configuration, persistent state, or upstream wire changes.
