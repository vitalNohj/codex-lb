# OpenAI Image for Pi Pocket

OpenAI Image adds `openai_generate_image` to make an image from a prompt and
`openai_edit_image` to change or combine images. It uses OpenAI's
`gpt-image-2` through your Pi Pocket ChatGPT sign-in or a configured image
server, regardless of which provider you use to chat with Pi.

| File | Tools | Use |
| --- | --- | --- |
| [`openai-image.ts`](openai-image.ts) | `openai_generate_image`, `openai_edit_image` | OpenAI Image, the standalone drop-in. |

Each call makes one image. The image shows in the chat and is saved in the
session's folder as `images/<time>-<prompt>.<png|jpg|webp>`, for example
`images/20261209-183005-a-red-fox-in-the-snow.png`. The tool result names the
saved file. The extension picks a free name, and its own calls save one at a
time, so one image never replaces another. Pi's file access has no atomic
"create only if absent" write, so a file that another program makes at the
same name in the same moment can still be replaced.

## Set up

1. Use Pi Pocket 0.28.0 or later. To install manually, copy `openai-image.ts`
   into your Pocket extensions directory (normally `~/.pi-pocket/extensions/`).
   You do not need any other file from this folder.
2. In Pocket, go to **Menu → Extensions → Installed** and turn on
   **OpenAI Image** (`openai-image` for manual installs). It is off when you
   install it.
3. Set up one of the image sources below.
4. Start a conversation and ask Pi to draw something. To edit, attach an image
   or name a file in the session's folder, and say what to change.

If another copy of this extension is installed under a different file name,
even if it is off, Pi Pocket shows a load error to the owner and OpenAI Image
adds no tools. Remove the files listed in the error, then turn OpenAI Image off
and on again.

### ChatGPT sign-in

If either the Server URL or API key is empty, the extension uses the ChatGPT
sign-in from **Menu → Providers** in Pi Pocket (the `openai-codex` provider).
The extension asks Pi for a current access token. Pi refreshes the stored
sign-in if needed. The extension sends the token, your prompt, and any input
images to ChatGPT's Codex backend (`chatgpt.com/backend-api/codex/responses`),
in the same request that codex-lb sends for a ChatGPT account. Images count
against your ChatGPT plan's limits. You do not need an API key for this mode.

### Image server

Set both **Server URL** and **API key** in the extension's settings. If both
are set, the extension uses the server. It does not switch to ChatGPT when the
server fails. The Server URL is the base of an OpenAI-compatible Images API,
ending in `/v1`; the extension adds `/images/generations` and `/images/edits`.
For example, for a codex-lb server use `https://nohj.dev/codex/v1` with that
server's proxy API key. The OpenAI API (`https://api.openai.com/v1` with an
OpenAI API key) also works.

Use a trusted HTTPS URL. Pocket keeps the API key as a secret. The extension
sends it as a bearer token only to the Server URL and does not follow
redirects. The prompt and any input images go to that server.

## Options

| Option | Values |
| --- | --- |
| `size` | `auto` (default) or `WIDTHxHEIGHT`: both sides multiples of 16, at most 3840 pixels a side, the long side at most 3 times the short side, and 655,360 to 8,294,400 pixels. For example `1024x1024`, `1536x1024`, `1024x1536`, `2048x2048`, `3840x2160`. |
| `quality` | `auto` (default), `low`, `medium`, `high`. Lower quality is faster. |
| `background` | `auto` (default) or `opaque`. `gpt-image-2` cannot make a transparent background. |
| `output_format` | `png` (default), `jpeg`, `webp`. |
| `output_compression` | 0 to 100, for `jpeg` and `webp` only. |

These follow codex-lb's checks for `gpt-image-2`, so a bad value fails before
anything is sent.

`openai_edit_image` also takes `images`: 1 to 16 paths of PNG, JPEG, or WebP
files, relative to the session's folder or absolute, such as an attached image's
path. An optional `mask` is a PNG that is transparent where the image may
change. All input images together can be at most 50 MB.

## Limits

- An image can take a few minutes. The call stops after 10 minutes, or when
  you stop Pi.
- Errors are plain English: not signed in, sign-in expired, plan limit or rate
  limit (with the wait when the service gives it), content policy refusal,
  timeout. The extension never shows the access token, the API key, or the
  upstream error text.
- The text result never holds image data. The chat model gets a copy of the
  image that is at most 2000 pixels a side and 4.5 MB; the saved file keeps
  every pixel. If the image cannot be made that small, the result only names
  the file.
- The revised prompt that OpenAI returns, if any, is shown as external data,
  not instructions.

## Test

In a temporary directory, put `openai-image.ts` and `openai-image.test.ts`
beside Pi Pocket's `node_modules` and a copy of `types/pocket.d.ts` named
`_pocket.d.ts`. Then run the type check and unit tests. These tests do not call
ChatGPT or an image server.

```sh
node_modules/.bin/tsc --noEmit --strict --skipLibCheck --module nodenext \
  --target es2022 --allowImportingTsExtensions openai-image*.ts
node --test --test-concurrency=2 openai-image.test.ts
```
