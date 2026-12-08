## ADDED Requirements

### Requirement: Codex LB Web Search registers distinct tools

The self-contained `codex-lb-web-search.ts` drop-in MUST support Pi Pocket
0.28.0 and later. It MUST offer `codex_lb_web_search` and
`codex_lb_web_fetch` with the same search and public fetch behavior as the
original `web-search.ts`, which MUST remain unchanged.

#### Scenario: Load without the original Codex LB drop-in

- **WHEN** the owner turns on Codex LB Web Search and the original Codex LB drop-in is not installed
- **THEN** only the two prefixed tool names are registered by Codex LB Web Search
- **AND** an unrelated or unreadable `web-search.ts` does not block the load

### Requirement: Codex LB Web Search detects the original drop-in

The drop-in MUST check for the published versions of the original Codex LB
`web-search.ts` when it loads. If the original is present, the new drop-in
MUST NOT register tools in that load and MUST give the owner one message
that tells them to remove the older file.

#### Scenario: The original Codex LB drop-in is still installed

- **GIVEN** the original file is still in the server's drop-in directory, even if it is off
- **WHEN** Codex LB Web Search loads
- **THEN** it registers no tools and reports the old file and how to remove the conflict
- **AND** the owner can turn on Codex LB Web Search after removing the old file
