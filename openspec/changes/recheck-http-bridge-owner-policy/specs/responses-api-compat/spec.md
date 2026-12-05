## ADDED Requirements

### Requirement: A known owner with an empty routing pool stays bound

When initial HTTP bridge selection finds a policy-eligible owner unavailable and the scoped routing pool is empty, the bridge MUST return the existing `previous_response_owner_unavailable` result. It MUST NOT retire the durable owner or try an unanchored submission in response to that result.

#### Scenario: Every account in scope is inactive

- **GIVEN** the bridge has proven the required owner and it matches the request policy
- **WHEN** initial selection finds no administratively routable account in scope
- **THEN** no upstream turn is submitted and the bridge returns `previous_response_owner_unavailable`
- **AND** the durable owner and continuation reference remain intact
