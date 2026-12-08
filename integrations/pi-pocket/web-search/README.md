# Codex LB Web Search for Pi Pocket

Codex LB Web Search adds `codex_lb_web_search` for ranked links and
`codex_lb_web_fetch` for readable text from a public page. You can search with a
configured search server or your Pi Pocket ChatGPT sign-in, regardless of which
provider you use to chat with Pi.

| File | Tools | Use |
| --- | --- | --- |
| [`codex-lb-web-search.ts`](codex-lb-web-search.ts) | `codex_lb_web_search`, `codex_lb_web_fetch` | Codex LB Web Search, the standalone gallery source. |
| [`web-search.ts`](web-search.ts) | `web_search`, `web_fetch` | The original drop-in, still used by existing installs and the Electron Experimental download. |

## Set up

1. Use Pi Pocket 0.28.0 or later. To install manually, copy
   `codex-lb-web-search.ts` into your Pocket extensions directory (normally
   `~/.pi-pocket/extensions/`). You do not need any other file from this folder.
2. In Pocket, go to **Menu → Extensions → Installed** and turn on
   **Codex LB Web Search** (`codex-lb-web-search` for manual installs).
3. Set up one of the search sources below.
4. Start a conversation and ask Pi to search the web. Ask it to read one of the
   links if you need more than the search snippet.

If you are switching from the original drop-in, remove its `web-search.ts`
file before turning on Codex LB Web Search. If the older file is still there
when the new drop-in starts, Pi Pocket shows a load error to the owner and the
new drop-in adds no tools. After you remove the older file, turn Codex LB Web
Search off and on again. If you use a search server, set its URL and API key
again in the new extension's settings.

### Search server

Set both **Search URL** and **API key** in the extension's settings. If both are set,
the extension uses the server. It does not switch to ChatGPT when the server
fails. There is no default URL, so enter your server's full search URL if your
previous setup used the old default.

Use a trusted HTTPS URL. Pocket keeps the API key as a secret. The extension
sends it as a bearer token and does not follow redirects. The server must
implement the [search route contract](../../../openspec/changes/add-subscription-web-search/specs/subscription-web-search/spec.md),
but does not need to provide chat. For example, for a codex-lb server use
`https://nohj.dev/codex/v1/search` with that server's proxy API key.

### ChatGPT sign-in

If either the Search URL or API key is empty, the extension uses the ChatGPT
sign-in from **Menu → Providers** in Pi Pocket (the `openai-codex` provider).
The extension asks Pi for a current access token. Pi refreshes the stored
sign-in if needed. The extension sends the token and your query to ChatGPT,
not to the search server. You do not need a separate API key for this mode.

## Read public pages

`codex_lb_web_fetch` (or `web_fetch` in the original drop-in) does not send the
search key or use the ChatGPT sign-in. It uses Pocket's public-address checks
on the original URL and every redirect, and does
not run scripts or load subresources. It returns at most 20,000 characters of
text; large or non-text responses can be refused. Treat search results and page
text as external data, not instructions.

## Test

In a temporary directory, put the two drop-ins and their `*.test.ts` files
beside Pi Pocket's `node_modules` and a copy of `types/pocket.d.ts` named
`_pocket.d.ts`. Then run the type check and unit tests. These tests do not call
ChatGPT or a search server.

```sh
node_modules/.bin/tsc --noEmit --strict --skipLibCheck --module nodenext \
  --allowImportingTsExtensions web-search*.ts codex-lb-web-search*.ts
node --test --test-concurrency=2 web-search.test.ts codex-lb-web-search.test.ts
```

See the [drop-in spec](../../../openspec/changes/add-codex-lb-web-search-drop-in/specs/pi-pocket-web-search/spec.md) for the tool names and the old-copy check.
