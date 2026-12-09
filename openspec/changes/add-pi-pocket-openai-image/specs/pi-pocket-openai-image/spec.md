## ADDED Requirements

### Requirement: OpenAI Image generates and edits images

The self-contained `openai-image.ts` drop-in MUST support Pi Pocket 0.28.0 and
later. It MUST offer `openai_generate_image` and `openai_edit_image`, make one
`gpt-image-2` image per call, show the image in the chat, and save it in the
session's folder under `images/` with a name that is free when it checks.
Its own saves MUST run one at a time, so two of its calls never take the same
name.

#### Scenario: Generate an image

- **WHEN** Pi calls `openai_generate_image` with a prompt
- **THEN** the image shows in the chat
- **AND** the result text names the saved file and holds no image data

#### Scenario: Edit images

- **WHEN** Pi calls `openai_edit_image` with a prompt and paths of PNG, JPEG, or WebP files, and optionally a mask
- **THEN** the files and mask are sent as input images and the edited image is saved and shown

### Requirement: OpenAI Image uses the ChatGPT sign-in or a configured server

When the Server URL or the API key is empty, the drop-in MUST use the Pi
Pocket `openai-codex` OAuth sign-in, refreshed by Pi, and send the same
Responses request that codex-lb sends to ChatGPT for image generation. When
both are set, it MUST call `/images/generations` or `/images/edits` under the
Server URL with the API key and MUST NOT fall back to ChatGPT.

#### Scenario: Image server is set

- **GIVEN** a Server URL and an API key are set
- **WHEN** an image tool runs
- **THEN** the request goes only to the Server URL, with the key as a bearer token, and redirects are not followed

### Requirement: OpenAI Image fails safely

The drop-in MUST check sizes like codex-lb before sending. It MUST report a
missing or expired sign-in, plan or rate limits with any reset wait, content
policy refusals, and timeouts in plain English. It MUST NOT put the access
token, the API key, upstream error text, or image data in the result text. It
MUST stop when the tool call is stopped or after 10 minutes.

#### Scenario: A plan limit is reached

- **WHEN** the upstream service reports a usage limit with a reset time
- **THEN** the tool fails with a plain message that gives the wait and no upstream text

### Requirement: OpenAI Image detects other copies

When it loads, the drop-in MUST check the extensions directory for other
copies of itself under other file names. If one is present, even if it is off,
it MUST NOT register tools and MUST give the owner one message that names the
files to remove.

#### Scenario: A second copy is installed

- **GIVEN** a copy of the drop-in under another file name in the extensions directory
- **WHEN** OpenAI Image loads
- **THEN** it registers no tools and names the copy to remove
