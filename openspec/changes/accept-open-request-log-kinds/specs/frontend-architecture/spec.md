## ADDED Requirements

### Requirement: Request Logs accepts and displays request kinds
The dashboard MUST accept any string in `requestKind` and `connectionRequestKind` in a request-log row and preserve it without rewriting it. Known kinds MUST retain their literal types.

#### Scenario: A page contains a web search and a future request kind
- **GIVEN** a request-log response contains a row with `requestKind: "codex_control_alpha_search"` and a row with an unrecognized request kind and connection request kind
- **WHEN** the dashboard parses and renders the page
- **THEN** both rows render without a schema error
- **AND** the web search row and its details show the localized label for “Web search”
- **AND** the other row and its details show the unrecognized request kind verbatim
