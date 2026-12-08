## Why

The Pi Pocket gallery already has an extension with the generic web tool names.
OpenAI Web Search needs a standalone source file with distinct names for the
gallery, without breaking installs that use the original file.

## What Changes

- Publish OpenAI Web Search as `openai-web-search.ts` with prefixed tool names.
- Refuse to load it when the original drop-in or the previous gallery drop-in
  is still installed.
- Keep `web-search.ts` unchanged.

## Capabilities

### New Capabilities

- `pi-pocket-web-search`: the OpenAI Web Search drop-in for the Pi Pocket gallery.

## Impact

Only the Pi Pocket integration changes. Search routes, their wire contracts,
the Electron download, and the gallery index do not change.
