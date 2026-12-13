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
time, so its own calls do not replace each other's images. It writes to a
hidden temporary file, checks the name again, then renames the complete image.
Pi does not offer a no-replace rename, so another program could still take the
name between the final check and the rename.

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
| `quality` | `auto` (default), `low`, `medium`, `high`. Use `low` for quick drafts and `high` for final images and faces. |
| `background` | `auto` (default) or `opaque`. `gpt-image-2` cannot make a transparent background. |
| `output_format` | `png` (default), `jpeg`, `webp`. |
| `output_compression` | 0 to 100, for `jpeg` and `webp` only. |
| `prompt_mode` | `verbatim` sends the prompt word for word. `rewrite` lets the relay model study the input images and expand the prompt before it draws. |
| `relay_model` | The model that passes the prompt to the image model, such as `gpt-6-sol`. |
| `relay_thinking` | The relay model's reasoning effort: `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, or `max`. |

These follow codex-lb's checks for `gpt-image-2`, so a bad value fails before
anything is sent.

### Relay options

The relay is the chat model that receives the request and calls the image
model. Each call can set `prompt_mode`, `relay_model`, and `relay_thinking`.
A call that omits one uses the matching setting in the extension's settings:

| Setting | Default | Use |
| --- | --- | --- |
| **Prompt mode** | Word for word | Word for word sends Pi's prompt unchanged. Rewrite first lets the relay expand it, as ChatGPT does. |
| **Relay model** | Empty | Empty uses `gpt-6-luna`, or `gpt-5.6-luna` then `gpt-5.5` when it is not available. |
| **Relay thinking** | Auto | Auto uses `low` for word for word and `medium` for rewrite first. |

With the ChatGPT sign-in, a chosen relay model must be in Pi's ChatGPT model
list, and a chosen thinking level must be one that Pi says the model supports.
Otherwise the call fails before it sends anything. Auto thinking uses the
nearest level the model supports. If Pi lists no default relay, only Auto
thinking works. A blank `relay_model` in a call fails; a
blank **Relay model** setting means the default. With an image server, the extension
sends only the options that differ from the defaults, as `prompt_mode`,
`relay_model`, and `relay_reasoning_effort`. Codex LB checks them and refuses
an unknown model. The OpenAI API and other servers do not accept these
fields, so keep the defaults there.

In rewrite mode the image model draws from the relay's prompt, not Pi's. The
tool result shows the revised prompt when the service returns one.

`openai_edit_image` also takes `images`: 1 to 16 paths of PNG, JPEG, or WebP
files, relative to the session's folder or absolute, such as an attached image's
path. The tool sends images in the order given. Put the base image first, then
references or inserts. All input images together can be at most 50 MB.

For an edit, use the requested output size or shape. If none is requested,
set `size` to the base image's dimensions if valid. Otherwise scale and round
both sides within the limits above to stay close to its aspect ratio. For
example, a 1500×1000 base can use `1536x1024`. Leaving `auto` can change the
shape.

For an edit to one region, make a separate opaque PNG at the base image's
exact pixel dimensions. Erase only the region to edit to full transparency
and pass the PNG's path as `mask`. Ask to keep everything outside that region
unchanged. Do not use the input image itself as the mask.

Pi's edit guide says which route is active without showing the Server URL or
API key. ChatGPT sign-in supports this transparency rule. With a configured
server, use `mask` only if you know it honors the rule. Omit `mask` with the
Codex LB Images API: it currently tells the model to edit opaque regions
instead. Describe the region to edit in the prompt. For identical pixels
outside the edit, composite the edited region back onto the original.

## Write the prompt

In verbatim mode (the default), the tools send the `prompt` word for word to
the image model. Write the full instructions there. In rewrite mode, the relay
model expands the prompt first, so a short request also works. Add useful
details only when the request is generic. For complex prompts, name the use case and use short labels as needed: Input
images, Subject, Style/medium, Composition/framing, Lighting/mood,
Constraints, and Avoid. Quote any text that must appear and say where it goes.

Name each input by what it shows and what it supplies, not by position alone.
Say what to change and what must stay unchanged. For example:

> **Use case:** compositing. **Input images:** Base — black-and-white photo of
> the man in the desert. Reference — portrait of the bearded man with glasses.
> **Change:** Replace only the face in the desert photo. Keep the beard and
> glasses from the reference. **Constraints:** Keep the base's pose, framing,
> lighting, and background. Match its black-and-white tones and film grain.

Inspect the result. If it misses the request, try once more with one targeted
change and repeat what must stay unchanged.

This prompt guidance draws on the [OpenAI Codex `imagegen` skill (Apache 2.0)](https://github.com/openai/codex/blob/main/codex-rs/skills/src/assets/samples/imagegen/SKILL.md)
and [OpenAI's image prompting guide](https://developers.openai.com/api/docs/guides/image-prompting#prompting-fundamentals).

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
`_pocket.d.ts`. In that temporary directory, mark the files as ES modules and
run the type check and unit tests. These tests do not call ChatGPT or an image
server.

```sh
printf '%s\n' '{"type":"module"}' > package.json
node_modules/.bin/tsc --noEmit --strict --skipLibCheck --module nodenext \
  --target es2022 --allowImportingTsExtensions openai-image*.ts
node --test --test-concurrency=2 openai-image.test.ts
```
