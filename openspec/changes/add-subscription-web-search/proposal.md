## Why

Pi Pocket needs current web results. The fork already sends Codex search through
connected ChatGPT subscriptions, but its raw control endpoint is not a stable
client contract.

## What Changes

- Add `POST /v1/search` on the existing provider base URL, backed by the
  connected subscriptions. Require a codex-lb key and limit search per key.
- Log both search routes as search without storing the query text.
- Ship a Pi Pocket drop-in for search and credential-free public page fetch.

## Capabilities

### New Capabilities

- `subscription-web-search`: normalized search backed by subscription accounts,
  with a configurable Pocket client.

## Impact

Backend route, two optional process-level capacity settings, and a standalone
Pocket extension. No migration, paid-provider account, or Pi Pocket core change.
