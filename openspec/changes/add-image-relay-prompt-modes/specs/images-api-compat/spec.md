## ADDED Requirements

### Requirement: Image relay prompt mode, model, and reasoning effort

`/v1/images/generations`, `/v1/images/edits`, and their
`/backend-api/codex/images/*` aliases MUST accept three optional fields:
`prompt_mode`, `relay_model`, and `relay_reasoning_effort`. The multipart edit
route MUST accept them as form fields, and the JSON routes as body fields.

`prompt_mode` MUST be `verbatim` or `rewrite` (case-insensitive) and MUST
default to `verbatim`. In `verbatim` mode the internal Responses request MUST
use the existing instructions that mirror the caller's prompt verbatim into
the `image_generation` tool. In `rewrite` mode it MUST use instructions that
tell the relay model to study the request and every input image, rewrite the
request into one complete, detailed image prompt that keeps every requested
detail and exact quoted text and adds only helpful specifics, and then call
`image_generation` exactly once with that prompt. Both modes MUST force the
`image_generation` tool choice, and the public response MUST return the image
model's `revised_prompt` as before.

When `relay_model` is omitted, the relay model MUST be `gpt-6-luna` if the
registry gives it nonempty plan visibility without suppression, and otherwise
the internal host selection order. For an edit, a default candidate whose
registry input modalities omit `image` MUST be skipped, and an edit whose
resulting relay still omits `image` MUST be refused. An empty or missing
modality list means unknown and MUST NOT block an edit. An explicit `relay_model` MUST be a
subscription model with nonempty registry plan visibility and no suppression;
an edit relay MUST also accept image input when the registry lists its input
modalities. Any other value MUST be refused and MUST NOT be replaced by another
model.

`relay_reasoning_effort` MUST be one of `none`, `minimal`, `low`, `medium`,
`high`, `xhigh`, or `max` (case-insensitive). Listed efforts MUST be compared
as wire values (a listed `ultra` counts as `max`). When the registry lists the
relay model's efforts, an explicit value other than `none` and `minimal` MUST
be one of them. `minimal` MUST become the lowest listed effort by effort rank
(`low` < `medium` < `high` < `xhigh` < `max`), whatever the catalog order.
When omitted, the effort MUST be `low` for `verbatim` and `medium` for
`rewrite`, or the model's default effort when it does not list that value.
A reasoning effort that the API key or a matching limit rule enforces MUST
replace the resolved effort, after the same support check as an explicit
`relay_reasoning_effort`: one the relay model does not list MUST return HTTP
400 with `param` `relay_reasoning_effort` that names the enforced effort. The internal Responses request MUST carry the
resulting effort as `reasoning.effort`.

An invalid field MUST return HTTP 400 with an `invalid_request_error`
envelope whose `param` names the field, before any upstream request. An
explicit `relay_model` MUST pass the API key's model allowlist and an explicit
`relay_reasoning_effort` MUST pass its reasoning-effort allowlist; defaults
remain internal and are not checked against those allowlists.

#### Scenario: Caller sends none of the fields

- **WHEN** an Images request omits `prompt_mode`, `relay_model`, and `relay_reasoning_effort`
- **AND** the registry serves `gpt-6-luna`
- **THEN** the internal request uses the verbatim instructions, model `gpt-6-luna`, and `reasoning.effort` `low`

#### Scenario: Caller asks for a rewrite with a chosen relay

- **WHEN** a request sends `prompt_mode=rewrite`, `relay_model=gpt-6-sol`, and `relay_reasoning_effort=high`
- **THEN** the internal request uses the rewrite instructions, model `gpt-6-sol`, and `reasoning.effort` `high`
- **AND** the response returns the image model's `revised_prompt`

#### Scenario: Unknown relay model

- **WHEN** a request sends a `relay_model` that the registry does not serve
- **THEN** the route returns HTTP 400 with `param` `relay_model` and sends nothing upstream

#### Scenario: Unsupported reasoning effort

- **WHEN** a request sends a `relay_reasoning_effort` that the relay model does not list
- **THEN** the route returns HTTP 400 with `param` `relay_reasoning_effort`

#### Scenario: Restricted API key

- **WHEN** a key that allows only `gpt-image-2` sends an explicit `relay_model` outside its allowlist
- **THEN** the route returns HTTP 403 `model_not_allowed`
- **AND** the same key without `relay_model` still uses the default relay

#### Scenario: API key with an enforced reasoning effort

- **WHEN** a key that enforces reasoning effort `low` sends `relay_reasoning_effort=xhigh`
- **THEN** the internal request carries `reasoning.effort` `low`

#### Scenario: Enforced effort that the relay model does not support

- **WHEN** a key that enforces reasoning effort `max` sends a `relay_model` that does not list `max`
- **THEN** the route returns HTTP 400 with `param` `relay_reasoning_effort` and sends nothing upstream
