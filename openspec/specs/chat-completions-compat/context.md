# Chat Completions Compatibility Context

## Purpose and Scope

This capability aligns `POST /v1/chat/completions` with OpenAI’s expectations by mapping chat requests to Responses, preserving streaming behavior, and returning OpenAI-compatible error envelopes.

See `openspec/specs/chat-completions-compat/spec.md` for normative requirements.

## Rationale and Decisions

- **Mapping to Responses:** Chat Completions are derived from the Responses stream to keep behavior consistent across endpoints.
- **Responses-shaped passthrough:** Some OpenAI-compatible clients send `input` through `/v1/chat/completions`; those payloads are treated as Responses requests after chat-level validation.
- **Strict role/content rules:** System/developer messages are text-only; user content parts are validated for supported types.
- **Usage streaming:** When `stream_options.include_usage` is enabled, usage appears in the final chunk while earlier chunks include `usage: null`.
- **Obfuscation passthrough:** `stream_options.include_obfuscation` is forwarded to upstream when present.
- **Unified sidecar routing:** the enabled integrations share one resolver so a model has exactly one sidecar owner. Exact full-model entries are checked before prefixes across all enabled integrations, then longest matching prefix wins, with `SIDECAR_PROVIDER_ORDER` in `app/modules/proxy/sidecar_routing.py` retained only as a deterministic tie-break. Product-disabled integrations are excluded before resolution even when persisted configuration remains enabled.

### Function tool strictness

Chat Completions defaults to non-strict function calling when `strict` is omitted.
Responses may normalize an omitted flag into a strict schema, which can make
optional arguments required. When converting non-empty chat `messages`, codex-lb
sends `strict: false` for function tools whose flag is omitted or null. It keeps
explicit booleans and the original parameter schema.

For example, `lookup_record(record_id, grep?, context?)` keeps only `record_id`
required after conversion. The explicit false prevents Responses from applying
its different omission default. Native Responses requests and Responses-shaped
chat requests with absent or empty `messages` keep their original flags and
omissions because they already use Responses semantics.

See the [strictness requirement](spec.md#requirement-preserve-chat-completions-function-strictness-defaults)
and [OpenAI's strict-mode documentation](https://developers.openai.com/api/docs/guides/function-calling#strict-mode).

## Constraints

- Oversized image data URLs (>8MB) are dropped from user inputs.
- Audio input (`input_audio`) is not supported and is rejected.
- Built-in Responses tools are preserved only on the Responses-shaped passthrough path; ordinary chat-message payloads keep the narrower chat tool policy.
- Omitted top-level `tools` stay omitted on the mapped Responses payload. `default_factory=list` plus an unconditional `to_responses_request()` write used to synthesize `"tools": []` and mark the field as set, which bypassed the Responses omit path (issue #1184). An explicit client-sent `[]` is still forwarded.
- `response_format` is translated to `text.format` with JSON schema validation.

## Failure Modes

- **Upstream stream failure:** Emit an error chunk, then terminate with `data: [DONE]`.
- **Non-stream failures:** Return an OpenAI error envelope. HTTP status follows
  the same map as non-stream `/v1/responses` (`429` for `rate_limit_exceeded`,
  not a blanket 502). The upstream Responses generator is closed so reservation
  finalizers run even when the first collected event is `response.failed`.
- **Invalid content types:** Reject with `invalid_request_error`.

## Examples

Streaming request with usage:

```json
{
  "model": "gpt-5.2",
  "messages": [{"role": "user", "content": "hi"}],
  "stream": true,
  "stream_options": { "include_usage": true }
}
```

Responses-shaped chat request with a built-in tool:

```json
{
  "model": "gpt-5.2",
  "input": [{"role": "user", "content": [{"type": "input_text", "text": "Generate an image."}]}],
  "tools": [{"type": "image_generation"}],
  "tool_choice": {"type": "image_generation"}
}
```

Sidecar full-model precedence example:

```json
{
  "model": "orcarouter/auto",
  "messages": [{"role": "user", "content": "hi"}]
}
```

If OpenRouter has prefix `orcarouter/` and OrcaRouter has full model `orcarouter/auto`, the full-model pass routes this request to OrcaRouter and forwards `orcarouter/auto` unchanged. A different model such as `orcarouter/other` can still fall through to OpenRouter's prefix route when no exact full-model owner exists.

## Operational Notes

- Streaming chunk mapping is validated in unit tests.
- Integration tests cover include_usage and tool call finish reasons.
- Claude Opus 5.5 (`claude-opus-5-5`) and Sonnet 5.5 (`claude-sonnet-5-5`) are separate CLIProxyAPI wire ids. A configured strip prefix is removed and the rest of the id is forwarded as typed. Dotted spellings, release dates, and thinking or effort suffixes are not rewritten. A future id has no price and no output floor until those rows exist. Dashboard model aliasing connects a catalog id to a different upstream id.
- Claude thinking text for OpenAI-format clients needs a CLIProxyAPI payload override. CLIProxyAPI's Claude Code cloak sends `thinking.display: "updates"` to Anthropic, and that mode streams thinking blocks with no text, so clients such as Pi saw empty `reasoning_content` for `cc/claude-opus-5-5`. A client-sent `display` does not reach Anthropic: CLIProxyAPI sets its own. The live `~/.cli-proxy-api/config.yaml` on Dallas has this rule (added 2026-10-21, CLIProxyAPI 8.0.36, picked up by hot reload); keep it when editing that file, and add it again after a config rebuild:

  ```yaml
  requests:
    payload:
      override:
        - models:
            - name: "claude-*"
              protocol: "claude"
              from-protocol: "openai"
              match:
                - "thinking.type": "adaptive"
          params:
            "thinking.display": "summarized"
  ```

  Scope: only Claude requests that arrive in OpenAI chat format and already ask for adaptive thinking. Native Claude `/v1/messages` clients keep the `display` they send. codex-lb does not write this block; its session-affinity toggle edits only `routing` lines. Verified through codex-lb `/v1/chat/completions`: before, 0 characters of `reasoning_content` in each of 4 requests; after, 341 and 440 characters streamed in 38 and 45 chunks, and live Pi Pocket sessions show Opus thinking again. Check with a streamed `cc/claude-opus-5-5` request and count non-empty `reasoning_content` deltas.
