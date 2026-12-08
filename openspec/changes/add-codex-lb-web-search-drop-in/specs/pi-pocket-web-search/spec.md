## ADDED Requirements

### Requirement: OpenAI Web Search registers distinct tools

The self-contained `openai-web-search.ts` drop-in MUST support Pi Pocket
0.28.0 and later. It MUST offer `openai_web_search` and `openai_web_fetch`
with the same search and public fetch behavior as the original `web-search.ts`,
which MUST remain unchanged.

#### Scenario: Load without conflicting drop-ins

- **WHEN** the owner turns on OpenAI Web Search and neither older drop-in is installed
- **THEN** only `openai_web_search` and `openai_web_fetch` are registered by OpenAI Web Search
- **AND** an unrelated or unreadable `web-search.ts` does not block the load

### Requirement: OpenAI Web Search detects older drop-ins

The drop-in MUST check for a published version of the original `web-search.ts`
and for the previous gallery drop-in `codex-lb-web-search.ts` when it loads.
If either is present, the new drop-in MUST NOT register tools in that load
and MUST give the owner one message that names the older files to remove.

#### Scenario: An older drop-in is still installed

- **GIVEN** one or both older files are in the server's drop-in directory, even if they are off
- **WHEN** OpenAI Web Search loads
- **THEN** it registers no tools and reports every old file that must be removed
- **AND** the owner can turn on OpenAI Web Search after removing the files
