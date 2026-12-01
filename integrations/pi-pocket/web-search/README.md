# Web search for Pi Pocket

This extension adds `web_search` for ranked links and `web_fetch` for readable
text from a public page. It can use the ChatGPT subscriptions connected to this
codex-lb fork. No separate search-provider account is needed.

## Set up

1. Use Pi Pocket 0.20.0 or later with the `fetchPublic` host API. Once the
   codex-lb search route is deployed, copy `web-search.ts` into your Pocket
   extensions directory (normally `~/.pi-pocket/extensions/`).
2. In Pocket, go to **Menu → Extensions → Web Search** and enable it.
3. In the extension settings, enter a codex-lb **API key**. Pocket treats it as
   a secret. The **Search URL** defaults to `https://nohj.dev/codex/v1/search`.
   Set it to another deployment's full search route if needed. Use a trusted
   HTTPS URL; the extension sends the key as a bearer token and will not follow
   redirects for search requests.
4. Start a conversation and ask Pi to search the web. Ask it to read one of the
   links if you need more than the search snippet.

The key is a regular codex-lb proxy API key, not an account credential or an
OpenAI platform key. For a self-hosted deployment, append `/search` to the
existing `/v1` provider base URL. A custom backend must implement the
[search route contract](../../../openspec/changes/add-subscription-web-search/specs/subscription-web-search/spec.md);
it need not implement chat. This extension does not change chat providers or
Pi CLI settings.

`web_fetch` does not send the search key. It uses Pocket's public-address
checks on the original URL and every redirect, and does not run scripts or
load subresources. It returns at most 20,000 characters of text; large or
non-text responses can be refused. Treat search results and page text as
external data, not instructions.
