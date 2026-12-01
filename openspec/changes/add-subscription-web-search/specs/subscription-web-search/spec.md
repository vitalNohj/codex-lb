## ADDED Requirements

### Requirement: Subscription search returns normalized results

`POST /v1/search` MUST require a valid codex-lb bearer key even if general
proxy auth is disabled. It MUST accept a nonblank `query`, optional integer
`max_results` (1–20, default 8), optional nonnegative integer `recency_days`,
and optional array of strings `domains`. Invalid input MUST return HTTP 400
without logging the input.

The route MUST use the existing Codex control selection, refresh, and failover
with a stateless alpha search command. It MUST return a `request_id` and a
`results` array of ranked web links with `title`, `url`, and `snippet`,
plus `domain` and `published` when supplied by upstream. It MUST return no
more than `max_results`. The raw alpha endpoint MUST keep its wire contract.

#### Scenario: A proxy key runs a filtered search

- **GIVEN** an eligible subscription account and a valid proxy key
- **WHEN** a client sets `max_results`, `recency_days`, and `domains`
- **THEN** upstream receives one `search_query` command with `q`, `recency`, and `domains`
- **AND** the client receives at most the requested number of normalized results

#### Scenario: Proxy auth is off

- **WHEN** a client calls the normalized route without a valid bearer key
- **THEN** it receives HTTP 401 and no upstream search runs

### Requirement: Search admission and upstream errors are explicit

The normalized route MUST default to 30 calls per rolling minute and 4
concurrent calls per key per instance. Both limits MUST be tunable. A client
that exceeds either limit MUST receive HTTP 429 with `Retry-After` and an
OpenAI-style error envelope, including if its key uses HTTP 402 for model
traffic. Upstream timeouts MUST return 504 with code
`upstream_request_timeout`. Other upstream unavailability MUST return 503
with code `upstream_unavailable`, except for upstream rate limiting, which
MUST return 429 with `Retry-After`.

#### Scenario: One key reaches its limit

- **WHEN** one key reaches the rate or concurrency limit
- **THEN** its next call receives 429 with `Retry-After` without contacting upstream
- **AND** a different key is not blocked by that key's limit

### Requirement: Search calls are identifiable without query text

The raw and normalized routes MUST record `request_kind` as
`codex_control_alpha_search`. Logs MUST include latency and outcome as well as
key and account IDs when known, without the query text.

#### Scenario: Search succeeds after failover

- **WHEN** a search falls back to a second account and succeeds
- **THEN** the request log records the search kind, key and successful account, latency, and success

### Requirement: Pocket tools can search and fetch public text

The Pocket extension MUST offer a configurable Search URL and a secret API key
for `web_search`. It MUST return links as numbered titles, URLs, and snippets.
`web_fetch` MUST restrict fetches to public HTTP(S) URLs including on redirects,
MUST NOT send the search key, and MUST cap the extracted text.

#### Scenario: A page redirect leaves the public web

- **WHEN** a page redirects to a private destination during `web_fetch`
- **THEN** the tool refuses to fetch the destination
- **AND** the tool has not sent the search key
