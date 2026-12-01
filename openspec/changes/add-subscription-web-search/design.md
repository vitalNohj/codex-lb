## Decisions

- Translate one query to the published `pi-gpt-search` 1.1.0 alpha command and
  reuse Codex control selection, token refresh, upstream route policy, and
  failover. Keep the raw alpha endpoint's wire format intact. The translated
  route is stateless; it does not forward caller session or account headers.
- Search stays on the existing provider base URL, but there is no common
  standalone search capability to advertise. [OpenAI Responses web search](https://platform.openai.com/docs/guides/tools-web-search)
  and Chat Completions `web_search_options` produce model responses and
  citations. [OpenRouter web search](https://openrouter.ai/docs/guides/features/server-tools/web-search)
  is likewise a tool on model requests. The [LiteLLM Search API](https://docs.litellm.ai/docs/search/)
  is closer but selects a named search tool and defines its own options. Keep
  standalone search in the Pocket extension with its own URL and secret key.
- The limits protect local capacity and count admitted starts per key per
  process, not global account quota. Operators can set
  `CODEX_LB_PROXY_SEARCH_REQUESTS_PER_MINUTE` and
  `CODEX_LB_PROXY_SEARCH_MAX_CONCURRENT` for each deployment. Search keeps
  HTTP 429 with `Retry-After` even when a key opts into HTTP 402 for model
  traffic. An admitted request has up to 15 seconds to finish.
- `web_fetch` uses Pi Pocket's public fetch host primitive, not direct
  `fetch` on a tool argument. The host checks and pins DNS at connect time,
  and checks redirects again. The extension sends no auth headers on this tool.

## Example

`POST <base-url>/search` with a proxy bearer key and this JSON:

```json
{"query":"FastAPI official tutorial","max_results":3,"domains":["fastapi.tiangolo.com"]}
```

Read `results` for ranked links and `request_id` to find the request log.
An empty array is a successful search. Clients should wait for the interval
in `Retry-After` after a 429 and should not treat 503 or 504 as empty results.
