## Why

The Pi Pocket gallery already has an extension with the generic web tool names.
Codex LB needs a standalone source file with distinct names for the gallery,
without breaking installs that use the original file.

## What Changes

- Add Codex LB Web Search as `codex-lb-web-search.ts` with prefixed tool names.
- Refuse to load it when the original Codex LB drop-in is still installed.
- Keep `web-search.ts` unchanged.

## Capabilities

### New Capabilities

- `pi-pocket-web-search`: a gallery-ready Codex LB Web Search drop-in for Pi Pocket.

## Impact

Only the Pi Pocket integration changes. Search routes, their wire contracts,
the Electron download, and the gallery index do not change.
