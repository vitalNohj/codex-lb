# OpenAI Web Search for Pi Pocket

OpenAI Web Search adds `openai_web_search` for ranked links and
`openai_web_fetch` for readable text from a public page. You can search with a
configured search server or your Pi Pocket ChatGPT sign-in, regardless of which
provider you use to chat with Pi.

| File | Tools | Use |
| --- | --- | --- |
| [`openai-web-search.ts`](openai-web-search.ts) | `openai_web_search`, `openai_web_fetch` | OpenAI Web Search, the standalone gallery source. |
| [`web-search.ts`](web-search.ts) | `web_search`, `web_fetch` | The original drop-in, still used by existing installs and the Electron Experimental download. |

## Set up

1. Use Pi Pocket 0.28.0 or later. To install manually, copy
   `openai-web-search.ts` into your Pocket extensions directory (normally
   `~/.pi-pocket/extensions/`). You do not need any other file from this folder.
2. If you are switching from an older copy, uninstall the old gallery entry
   or remove the old file from the extensions directory. The old files are
   `web-search.ts` from this project and `codex-lb-web-search.ts` from the
   previous gallery entry. Leave unrelated `web-search.ts` files in place.
3. In Pocket, go to **Menu → Extensions → Installed** and turn on
   **OpenAI Web Search** (`openai-web-search` for manual installs).
4. Set up one of the search sources below. If you used a search server before,
   set its URL and API key again in the new extension's settings.
5. Start a conversation and ask Pi to search the web. Ask it to read one of the
   links if you need more than the search snippet.

If an older copy is still installed, even if it is off, Pi Pocket shows a
load error to the owner and OpenAI Web Search adds no tools. Remove the files
listed in the error, then turn OpenAI Web Search off and on again.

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

`openai_web_fetch` (or `web_fetch` in the original drop-in) does not send the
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
  --allowImportingTsExtensions web-search*.ts openai-web-search*.ts
node --test --test-concurrency=2 web-search.test.ts openai-web-search.test.ts
```

See the [drop-in spec](../../../openspec/changes/add-codex-lb-web-search-drop-in/specs/pi-pocket-web-search/spec.md) for the tool names and the old-copy check.
