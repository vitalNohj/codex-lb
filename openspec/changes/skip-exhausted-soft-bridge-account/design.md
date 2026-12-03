## Context

A warm bridge does not run ordinary account selection before each turn. Its account status and the pause cache cannot express fresh short-window exhaustion while a separate weekly window still has capacity.

## Decisions

- Read committed standard usage through the existing selection invalidation bus. Re-check timestamp and reset at reuse; missing, stale, or shorter-window evidence does not create a new block.
- Keep the old lane for response and turn-state ownership. Reuse a separate lane scoped by the original key, API key, model and service tier. The payload must pass the existing account-neutral check. Only scoped selection for the new lane excludes confirmed long short-window exhaustion.
- Check before submit. Do not add another attempt, change a payload, or reinterpret a generic 503. The existing connection and account caps still apply. New samples and elapsed resets can make the original account eligible again without administrative action.

## Risks / Trade-offs

The peer may miss the prompt cache. The original lane can still age out under normal bridge lifecycle rules. Usage visibility follows existing invalidation delivery rather than being synchronous with every usage write.
