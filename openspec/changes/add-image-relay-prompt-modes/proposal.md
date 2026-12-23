## Why

The Images routes always mirror the caller's prompt word for word through a
fixed internal host model at its default reasoning effort. Callers such as the
Pi Pocket OpenAI Image extension want a second option: let the relay model
study the input images and expand a short prompt into a full image prompt
before it draws, the way ChatGPT does. They also want to pick the relay model
and its reasoning effort per image.

## What Changes

- `/v1/images/generations`, `/v1/images/edits`, and their
  `/backend-api/codex/images/*` aliases accept three optional fields:
  `prompt_mode` (`verbatim` default, or `rewrite`), `relay_model`, and
  `relay_reasoning_effort`.
- `verbatim` keeps today's instructions exactly. `rewrite` uses new
  instructions that tell the relay model to rewrite the request into one
  complete, detailed image prompt, keep every requested detail and exact
  quoted text, and call `image_generation` once with it.
- The default relay model becomes `gpt-6-luna` when the catalog serves it,
  else the internal Images host order (`gpt-5.6-sol`, `gpt-6-astra`, `gpt-5.5`).
- The internal request now sends `reasoning.effort`: `low` by default for
  `verbatim`, `medium` for `rewrite`.
- Bad values return 400 `invalid_request_error` with `param` set to the
  field. An explicit unknown relay model is refused, never replaced.
- An explicit `relay_model` or `relay_reasoning_effort` must pass the API
  key's model and reasoning-effort allowlists.

## Capabilities

### Modified Capabilities

- `images-api-compat`

## Impact

- `app/core/openai/host_models.py`, `app/core/openai/images.py`,
  `app/modules/proxy/images_service.py`, `app/modules/proxy/api.py`
- Settings reference note about the Images host model
- Callers that send none of the new fields keep today's behavior, except
  that the relay model moves to `gpt-6-luna` and the relay runs at `low`
  reasoning effort.
