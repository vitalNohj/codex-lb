## 1. Implementation

- [x] 1.1 Add `prompt_mode`, `relay_model`, and `relay_reasoning_effort` to
  the generation and edit request models and to both edit transports.
- [x] 1.2 Resolve and validate the relay options, with `gpt-6-luna` as the
  default relay when the catalog serves it.
- [x] 1.3 Send per-mode instructions and `reasoning.effort` on the internal
  Responses request.
- [x] 1.4 Check explicit relay fields against the API key's allowlists.

## 2. Verification

- [x] 2.1 Unit tests for option resolution and request shape.
- [x] 2.2 Integration tests for both routes, the Codex alias, 400 errors, and
  API key allowlists.
- [x] 2.3 Update the multipart OpenAPI schema test and the settings
  reference.
