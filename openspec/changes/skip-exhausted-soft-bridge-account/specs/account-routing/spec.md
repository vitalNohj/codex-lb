## ADDED Requirements

### Requirement: Long short-window exhaustion overrides soft Responses bridge affinity

Before submitting a self-contained HTTP Responses turn with soft prompt-cache affinity and no account or continuity pin, the bridge SHALL NOT reuse a native account with a fresh standard 5-hour observation at or above 100% and a known reset more than 3,600 seconds away. It SHALL select a replacement only within the request's existing native account, model, service-tier and API-key policy. The bridge SHALL retain existing response and turn-state ownership and SHALL NOT add any upstream replay. This gate SHALL NOT change shorter-window, unknown-quota, model-specific quota or hard-pin behavior.

#### Scenario: An eligible peer serves an independent turn

- **GIVEN** warm account A has just exhausted its 5-hour window, which resets in 2 hours, and still has weekly capacity
- **AND** healthy account B is compatible and in the same request scope
- **WHEN** a self-contained new turn arrives with only A's prompt-cache preference
- **THEN** only B receives the turn, with its input and tools unchanged
- **AND** a continuation that requires A remains bound to A

#### Scenario: None of the request's eligible accounts has quota

- **GIVEN** every eligible account would be skipped for confirmed exhaustion
- **WHEN** a self-contained new turn arrives on the exhausted warm lane
- **THEN** the bridge reports a quota error without submitting the turn outside the request scope

#### Scenario: The exhausted account refills

- **GIVEN** an account skipped because of a fresh short-window sample has recovered quota at refill
- **WHEN** a later eligible turn is admitted
- **THEN** the account can serve the turn without administrative pause or unpause
