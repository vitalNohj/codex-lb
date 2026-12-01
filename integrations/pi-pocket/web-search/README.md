# Web search for Pi Pocket

This extension adds `web_search` for ranked links and `web_fetch` for readable
text from a public page. You can search with a search server or your Pi Pocket
ChatGPT sign-in, regardless of which provider you use to chat with Pi.

## Set up

1. Use Pi Pocket 0.28.0 or later. Copy `web-search.ts` into your Pocket
   extensions directory (normally `~/.pi-pocket/extensions/`).
2. In Pocket, go to **Menu → Extensions → Web Search** and enable it.
3. Set up one of the search sources below.
4. Start a conversation and ask Pi to search the web. Ask it to read one of the
   links if you need more than the search snippet.

### Search server

Set both **Search URL** and **API key** in Web Search settings. If both are set,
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

`web_fetch` does not send the search key or use the ChatGPT sign-in. It uses
Pocket's public-address checks on the original URL and every redirect, and does
not run scripts or load subresources. It returns at most 20,000 characters of
text; large or non-text responses can be refused. Treat search results and page
text as external data, not instructions.

## Test

In a temporary directory, put `web-search.ts` and `web-search.test.ts` beside
Pi Pocket's `node_modules` and a copy of `types/pocket.d.ts` named `_pocket.d.ts`.
Then run the typecheck and unit tests (these tests do not call either server):

```sh
node_modules/.bin/tsc --noEmit --strict --skipLibCheck --module nodenext \
  --allowImportingTsExtensions web-search.ts web-search.test.ts
node --test --test-concurrency=2 web-search.test.ts
```
