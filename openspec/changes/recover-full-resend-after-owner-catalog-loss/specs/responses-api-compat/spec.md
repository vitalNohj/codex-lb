## ADDED Requirements

### Requirement: Verified unanchored full resend survives inactive-owner catalog loss

When local HTTP bridge creation finds that a paused, deactivated or reauthentication-required owner is missing from an active model catalog, the bridge MUST distinguish that availability failure from a known policy denial. It MAY move the turn only before upstream submission and only with a verified durable full resend that carries no response anchor, unresolved tool state or file ownership. It MUST use the existing validated account-neutral projection and fresh lane, keep the effective key, routing scope, model and tier, and preserve the old response owner. The bridge MUST record the account-neutral move. An empty eligible pool MUST NOT cause a new submission. A policy denial MUST remain fail-closed while its owner can still return; an owner that is also unavailable beyond the request deadline follows the policy-excluded owner retirement rule.

#### Scenario: A verified unanchored resend can use an eligible peer

- **GIVEN** the client's previous response belongs to an inactive account whose catalog was removed
- **AND** the follow-up is a verified unanchored full resend with no upstream submission
- **WHEN** another account is eligible under the same routing policy
- **THEN** the bridge submits the validated projection once on that account and records the move

#### Scenario: A peer loses exact catalog eligibility before the first send

- **GIVEN** the bridge selected a peer for a verified account-neutral resend
- **WHEN** the local catalog guard refuses the first send and cleanup leaves no durable operation or recovery attempt
- **THEN** the bridge excludes that peer and selects again under the same key, routing scope, model, tier and deadline
- **AND** it sends nothing to the refused peer and never replays a send that has started

#### Scenario: An immovable turn or empty pool does not dispatch

- **GIVEN** the previous owner's catalog was removed when it became inactive
- **WHEN** the turn carries a response anchor or lacks portable full-resend proof, or the scoped routing pool is empty
- **THEN** the bridge preserves the durable owner and returns an existing error without submitting the turn
