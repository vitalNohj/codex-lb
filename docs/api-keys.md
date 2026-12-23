# API Key Authentication

API key auth is **disabled by default**. In that mode, only local requests to the protected proxy routes can
proceed without a key; non-local requests are rejected until proxy authentication is configured. Enable it in
**Settings → API Key Auth** on the dashboard when clients connect remotely or through Docker, VM, or container
networking that appears non-local to the service.

When enabled, clients must pass a valid API key as a Bearer token:

```
Authorization: Bearer sk-clb-...
```

When keys are optional, clients that already have access may send a Codex-LB key to apply its account assignments and policies. An invalid Codex-LB key returns 401. A key does not change the existing connection requirements while global authentication is off.

## Protected routes

The protected proxy routes covered by this setting are:

- `/v1/*` (except `/v1/usage`, which always requires a valid key)
- `/backend-api/codex/*`
- `/backend-api/transcribe`

## Creating keys

Dashboard → API Keys → Create. The full key is shown **only once** at creation. Keys support optional expiration, model restrictions, and rate limits for tokens, cost, or credits (per day / week / month, or a one-time budget that never resets).

Keys can also be scoped to specific accounts, so a key draws quota only from the accounts assigned to it:

![API keys with assigned accounts](screenshots/apis-assigned-accounts.jpg)

## What a key holder can see

Besides proxying, a key can read some data about itself and its account pool. **Usage sections** (in the create and edit dialogs) decide what:

| Section | Grants | Default for new keys |
|---|---|---|
| Upstream limits | Pool-wide upstream quota: aggregate Codex windows in `/v1/usage`, and CLIProxyAPI credential quota in `/v1/quota-feed` | On |
| Account pool usage | The key's Codex account pool: pooled capacity in `/v1/usage` and the account list in `/api/fleet/summary` | On |
| Reset credits | Listing and redeeming the ChatGPT reset credits of the key's accounts at `/v1/reset-credit`. The listing includes account emails | **Off** |

With both Upstream limits and Account pool usage, a key also sees each account's email and usage in `/api/fleet/summary`, its rows in `/v1/quota-feed`, pool traffic in `/api/fleet/observability`, and may start `POST /api/fleet/refresh`. **Settings → Hide upstream quota from API keys** turns off everything the first two sections grant, and the `x-codex-*` quota headers on proxied responses, for every key. It does not change Reset credits.

A key always sees its own usage, limits and expiry in `/v1/usage`, and its own limits in `/api/codex/usage` (credit windows, plus cost and token limits under `additional_rate_limits`). Only enable Reset credits for keys you hold yourself: it lets the holder spend your ChatGPT reset credits.

### Capabilities by section

What an unshared key can reach, and what it needs:

| Capability | Endpoint | Needs |
|---|---|---|
| Own usage, limits and expiry | `/v1/usage`, `/api/codex/usage` | Always |
| Pool-wide upstream quota | `/v1/usage` `upstream_limits` | Upstream limits |
| CLIProxyAPI credential quota | `/v1/quota-feed` (Claude, xAI rows) | Upstream limits |
| Pooled Claude utilization | `/api/oauth/usage` | Always (empty while the privacy setting is on) |
| Pooled account capacity | `/v1/usage` `account_pool_usage` | Account pool usage |
| Account ids and status | `/api/fleet/summary` | Account pool usage |
| Account emails and per-account usage | `/api/fleet/summary`, Codex rows of `/v1/quota-feed` | Upstream limits and Account pool usage |
| Other traffic on the pool | `/api/fleet/observability` | Upstream limits and Account pool usage |
| Trigger a usage refresh | `POST /api/fleet/refresh` | Upstream limits and Account pool usage |
| List and redeem reset credits (with account emails) | `GET`/`POST /v1/reset-credit` | Reset credits |
| Warm up the pool's accounts | `POST /v1/warmup` | Always |
| Pool quota headers on responses | `x-codex-*` headers | Always (off while the privacy setting is on) |

### Shared keys

Turn on **Shared key** (create and edit dialogs) for a key you give to a friend or client. A shared key sees only its own usage, limits and expiry, whatever its usage sections say:

- `/v1/usage` and `/api/codex/usage` show only the key's own usage, limits and expiry.
- `/v1/reset-credit`, `/v1/quota-feed`, `/api/oauth/usage` and `/v1/warmup` answer `403 shared_api_key_not_allowed`; `/api/fleet/*` answers `403 permission_denied`.
- Proxied responses carry no `x-codex-*` quota headers.

While the toggle is on, the usage-sections picker is disabled. The sections are kept, so turning the toggle off restores what the key saw before. Shared keys carry a **Shared** badge in the key lists. New and existing keys are unshared.

### One-time budgets

A limit with the window **One-time (never resets)** (`lifetime` in the API) is a budget spent once. It is never reset by the hourly sweep, at admission, or by **Reset usage**; raise its maximum to top it up. Added to an existing key, it starts at everything the key has spent since it was created (as far back as request logs are kept).

- When it runs out, requests get `402 insufficient_quota` ("API key cost_usd lifetime budget exhausted"), with no reset time, because waiting does not help. `/v1/usage` shows the limit with `reset_at: null`.
- The final request in flight can take the budget a little past its maximum. Requests are not cut off mid-stream.
- A stream the client abandons after the upstream started answering is charged the amount reserved for it at admission, so disconnecting does not spend the budget for free. Before the upstream answers anything, the reservation is released.
- A **shared** key with any cost limit refuses a model that has no known price (`403 model_not_priced`), since its spend could not be measured. Unshared keys, and shared keys without a cost limit, keep serving every model. See [Model pricing](model-pricing.md).

Every account stays available to the key: the budget limits how much it spends, not where it is served.

## Credit limits

A `credits` rule is a local per-key budget based on the [published Codex text-token rates](https://learn.chatgpt.com/docs/pricing#token-rates). It does not debit purchased credits or reproduce the exact remaining allowance of a ChatGPT subscription. The dated supported-model rate card lives in `app/core/usage/credit_pricing.py`; unknown models are not assigned a guessed USD conversion rate.

Admission reserves estimated input and output usage. Settlement charges actual token counts, discounts cached input, and keeps the admitted model and requested tier even if the response uses different labels. Fast/Priority uses 2× the Standard credit rate; supported Ultrafast uses 6×. These are purchased-credit multipliers, not included-subscription multipliers. Flex and other unpriced tiers are refused when a credit rule applies. Use a supported model/tier or another limit type for such requests.

Fractions accumulate internally without rounding each request. Existing API fields remain integer whole credits: used credit is rounded down for display, and remaining credit is derived from that display value. A counter can therefore display zero before the first whole credit is consumed. Enforcement uses the precise counter and denies new requests once usage reaches the configured maximum; it does not stop an in-progress response at the exact boundary.

Adding a credit rule without resetting usage reconstructs its current window from that key's non-warmup request logs, including failed requests with reported tokens. Reconstruction uses the logged model and requested tier; an absent requested tier means Standard. Unpriced token-bearing history is rejected instead of treated as free. Editing the maximum preserves existing fractional usage. The existing reset option starts a fresh counter.

**Migration:** pause and drain every application writer before upgrading or downgrading. The migration converts existing credit counters and reservation entries to fractional storage units and adds an internal requested-tier field. Old and new writers cannot share those counters. Finish or release pending credit reservations with the legacy application before upgrading. The upgrade stops before conversion if pending legacy credit reservations remain, since the legacy ledger never saved their admitted pricing tiers. Existing values outside the signed 64-bit conversion range stop the upgrade before mutation. Downgrade restores whole-credit storage and discards fractions accumulated after upgrade.

## Codex-only models in `/v1/models`

Upstream marks some Codex models, such as `gpt-5.3-codex-spark`, as not supported in the API. The backend can
still serve them. "All models" keeps these models out of `/v1/models`. To list one for a client, select it in
the key's model restrictions. The picker labels these models **Not in All models**.

## Reasoning effort policies

A key can either enforce one reasoning effort or allow a selected non-empty set of client-requested efforts.
Leave the allowed-efforts selection empty to keep the existing unrestricted behavior. A request that explicitly
sets an effort outside its key's allowlist receives a `403 reasoning_effort_not_allowed` response. Requests that
omit a reasoning effort continue to use the model or upstream default.

The policy evaluates the effort selected by the client, including supported model aliases such as `-xhigh`.
Each configured effort is distinct: allowing `high` does not allow `xhigh`, and allowing `max` does not allow
`ultra`. The proxy still rewrites an allowed `ultra` request to the upstream wire value `max`.

![API key reasoning-effort policy](screenshots/apis-reasoning-efforts.jpg)

For wiring keys into each client, see [Client Setup](client-setup.md).

---

*Spec: [api-keys](https://github.com/Soju06/codex-lb/tree/main/openspec/specs/api-keys)*

## Compact cleanup failures

If compact settlement and its immediate fallback release both fail, the request reports `usage_settlement_failed`. Its reserved quota remains counted until the existing stale-reservation cleanup releases it; no endless retry task is retained. The cleanup scheduler runs hourly and normally requires six hours without a reservation update, with a 24-hour hard age limit. Recovery can therefore take hours after a storage outage. A process reporting no pending persistence tasks does not prove that all durable reservations were settled.

See the [API-key specification](https://github.com/Soju06/codex-lb/tree/main/openspec/specs/api-keys) for the cleanup contract.
