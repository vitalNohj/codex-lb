## Why

Pi Pocket users can search the web with their ChatGPT sign-in through OpenAI
Web Search, but cannot make images. codex-lb already generates images for
ChatGPT accounts. A Pi Pocket drop-in can do the same with the sign-in that
Pi Pocket already has, so it works on any Pi Pocket, with or without codex-lb.

## What Changes

- Add the `openai-image.ts` drop-in with `openai_generate_image` and
  `openai_edit_image`.
- Use the Pi Pocket ChatGPT sign-in by default, with the request that codex-lb
  sends to ChatGPT for image generation.
- Optionally use an OpenAI-compatible Images API, such as codex-lb's
  `/v1/images/generations` and `/v1/images/edits`, with an API key.
- Show each image in the chat and save it in the session's folder.

## Capabilities

### New Capabilities

- `pi-pocket-openai-image`: the OpenAI Image drop-in for Pi Pocket.

## Impact

Only the Pi Pocket integration changes. codex-lb's image routes, OpenAI Web
Search, the gallery index, and the Electron download do not change.
