## MODIFIED Requirements

### Requirement: Internal ownership and request logs honor dashboard contracts

Reserved realtime ownership is internal continuity state. Ordinary sticky-session operator APIs MUST hide it and MUST NOT delete it through single, bulk, filtered, or delete-all operations. The dashboard `RequestLogsResponseSchema` MUST accept a persisted full request row whose `requestKind` is `realtime_live` and transport is `websocket`.

#### Scenario: reserved owner is not an operator session

- **GIVEN** reserved realtime ownership and ordinary sticky-session rows exist
- **WHEN** an operator lists sessions or performs single, bulk, filtered, or delete-all cleanup
- **THEN** reserved rows are absent from list results and remain unchanged
- **AND** ordinary matching rows retain their existing behavior

#### Scenario: Recent Requests consumes a live sideband row

- **GIVEN** the backend returns a full persisted request row with `requestKind: "realtime_live"` and `transport: "websocket"`
- **WHEN** the dashboard parses the response
- **THEN** parsing succeeds with the typed `realtime_live` value preserved
