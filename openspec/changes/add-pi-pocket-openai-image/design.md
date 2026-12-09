## Context

codex-lb serves `/v1/images/generations` and `/v1/images/edits` and, for a
ChatGPT account, turns each request into one Responses request on
`chatgpt.com/backend-api/codex/responses` with a forced `image_generation`
tool (`app/core/openai/images.py`, `app/modules/proxy/images_service.py`).
OpenAI Web Search already shows how a Pi Pocket drop-in uses the ChatGPT
sign-in (`models.getAuth("openai-codex")` and the `chatgpt-account-id` claim).

## Decisions

- **Same upstream request as codex-lb.** The ChatGPT path sends codex-lb's
  instructions, `tool_choice: {"type": "image_generation"}`, the `gpt-image-2`
  tool options, `action: "edit"` and `input_image` parts for edits (mask last,
  with codex-lb's mask hint), and codex-lb's Codex client headers. It reads
  the image from the `image_generation_call` output item of the event stream.
  Copying the request keeps behavior that codex-lb has already proven for
  ChatGPT accounts.
- **Host model.** The Responses request needs a chat model. The drop-in uses
  the first of codex-lb's image host models that Pi's `openai-codex` catalog
  lists, and `gpt-5.6-luna` otherwise.
- **Server mode is the plain Images API.** With both a Server URL and an API
  key, the drop-in sends JSON to `/images/generations` and multipart form data
  to `/images/edits` under that base URL. It does not fall back to ChatGPT, so
  a server failure is never hidden.
- **Validation before sending.** Sizes follow codex-lb's `gpt-image-2` checks.
  Input files must be PNG, JPEG, or WebP by their bytes.
- **Files and chat.** The original bytes are saved under `images/` in the
  session's folder through Pi's execution environment, never over an existing
  file. The chat model gets a copy resized like Pi's `read` tool.
- **Errors and secrets.** Errors use fixed English text built from error codes
  and wait times only. Upstream messages, the token, the key, and image data
  never reach the result text. Requests do not follow redirects.
- **Time.** A call stops after 10 minutes or when the tool call is stopped.

## Risks

- ChatGPT's Codex backend is not a public API. The drop-in copies codex-lb's
  request, so a change upstream needs the same fix in both places.
