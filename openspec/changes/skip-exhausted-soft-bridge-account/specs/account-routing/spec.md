## ADDED Requirements

### Requirement: Long short-window exhaustion overrides soft Responses bridge affinity

Before submitting a self-contained HTTP Responses turn with soft prompt-cache affinity and no account or continuity pin, the bridge SHALL NOT reuse a native account with a fresh standard 5-hour observation at or above 100% and a known reset more than 3,600 seconds away. It SHALL select a replacement only within the request's existing native account, model, service-tier and API-key policy. The bridge SHALL retain existing response and turn-state ownership and SHALL NOT add any upstream replay. The bridge SHALL determine whether the current turn is pinned from that turn, not from prior continuations that used the lane. This gate SHALL NOT change shorter-window, unknown-quota, model-specific quota or hard-pin behavior.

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
- **AND** if any eligible account has a proven refill, the reset hint reports the earliest time all blocking windows of one such account clear

#### Scenario: Eligible accounts are blocked by different quota windows

- **GIVEN** A has a confirmed 5-hour refill with weekly headroom
- **AND** the normal selector reports a quota error for the remaining eligible accounts
- **WHEN** the bridge reports pool exhaustion for an independent turn
- **THEN** the reset hint preserves the earliest supported refill from both groups

#### Scenario: A prior continuation does not pin a new turn

- **GIVEN** a turn-state continuation used the now-exhausted warm lane on A
- **WHEN** an independent, unpinned turn arrives with only the same soft prompt-cache affinity
- **THEN** the turn can use an eligible peer without replacing the lane or aliases required by the existing continuation

#### Scenario: The exhausted account refills

- **GIVEN** an account skipped because of a fresh short-window sample has recovered quota at refill
- **WHEN** a later eligible turn is admitted
- **THEN** the account can serve the turn without administrative pause or unpause
